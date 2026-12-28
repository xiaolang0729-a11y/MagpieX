"""Single-owner iLink adapter, following @tencent-weixin/openclaw-weixin 2.4.10.

Wire reference: https://github.com/Tencent/openclaw-weixin (src/api, src/auth/login-qr.ts,
src/messaging/send.ts). No OpenClaw runtime is required. Keep one ILink per gateway
and a single outstanding login. Do not log the login URL, responses or account.
"""

import asyncio
import base64
import logging
import re
import secrets
from time import time_ns
from uuid import UUID

import httpx

from . import attachments, file_references, media_diagnostics, weixin_media, weixin_upload
from .media_limits import MAX_DOCUMENT_BYTES

_BASE = "https://ilinkai.weixin.qq.com"
_MAX_AGE_MS = 10 * 60 * 1000
_VERSION = (2, 4, 10)
_BASE_INFO = {"channel_version": ".".join(map(str, _VERSION)), "bot_agent": "WechatGateway/1.0"}
_HEADERS = {
    "iLink-App-Id": "bot",
    "iLink-App-ClientVersion": str(int.from_bytes(bytes(_VERSION), "big")),
}
_QR_STATUSES = {"wait", "scanned", "expired", "need_verifycode", "verify_code_blocked", "binded_redirect"}
_TYPING_TIMEOUT = 3
_IMAGE_TIMEOUT = 30
_TICKET = re.compile(r"[!-~]{1,8192}")


# HTTPX's INFO record includes the full URL. Both QR codes and CDN tickets
# are sensitive even when the caller has opted into verbose HTTP logging.
def _without_private_queries(record: logging.LogRecord) -> bool:
    message = record.getMessage()
    return (
        "/ilink/bot/get_qrcode_status" not in message
        and weixin_media.CDN not in message
        and weixin_upload.CDN not in message
        and "x-encrypted-param" not in message.lower()
    )


# httpcore DEBUG traces may contain the ticket returned in the upload headers.
for _logger in ("httpx", "httpcore.http11", "httpcore.http2"):
    logging.getLogger(_logger).addFilter(_without_private_queries)


class ILinkError(Exception):
    """No exception message contains server-supplied text or secrets."""


class PairingError(ILinkError):
    """Safe QR poll failure category. Only network_error is retryable."""

    _reasons = ("network_error", "identity_error", "missing_token", "invalid_host", "invalid_response")

    def __init__(self, reason: str):
        self.reason = reason if reason in self._reasons else "invalid_response"
        super().__init__(self.reason)


class SessionExpired(ILinkError):
    """Stop using these credentials until the owner reconnects."""


def _valid_unicode(value: object) -> bool:
    return isinstance(value, str) and not re.search(r"[\ud800-\udfff]", value)


def _required(value: object) -> str:
    if not _valid_unicode(value) or not value.strip():
        raise ILinkError("Missing or invalid iLink field")
    return value


def _ack_object(pairs):
    # JSON normally discards earlier duplicate fields, including a prior rejection.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous iLink receipt")
    return fields


def _check_send_ack(data: dict, client_id: str | None) -> None:
    # iLink may omit zero-valued fields, including both codes ({}). Don't turn a
    # different response envelope or a conflicting failure into a delivery receipt.
    allowed = {"ret", "errcode", "errmsg", "message_id", "msg_id", "client_id", "ok", "success"}
    if data.keys() - allowed:
        raise ILinkError("Unrecognized iLink receipt")
    for name in ("ret", "errcode"):
        value = data.get(name, 0)
        if type(value) not in (int, str) or value not in (0, "0"):
            raise ILinkError("Invalid iLink receipt code")
    message = data.get("errmsg", "")
    if not isinstance(message, str) or message.strip().lower() not in ("", "ok", "success"):
        raise ILinkError("iLink did not confirm delivery")
    if data.get("success", True) is not True or data.get("ok", True) is not True:
        raise ILinkError("iLink did not confirm delivery")
    for name in ("message_id", "msg_id"):
        if name in data and (
            type(data[name]) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(data[name]))
        ):
            raise ILinkError("Invalid iLink receipt ID")
    if "client_id" in data and _required(data["client_id"]) != client_id:
        raise ILinkError("Mismatched iLink receipt")


def _origin(value: object) -> str:
    # Only accept HTTPS service hosts. Reject userinfo, escapes, other ports,
    # query, fragments, paths, lookalikes and HTTP redirects even on trusted hosts.
    url = _required(value)
    if not re.fullmatch(r"https://[a-z0-9-]{0,16}ilinkai[a-z0-9-]{0,16}\.weixin\.qq\.com/?", url):
        raise ILinkError("Untrusted iLink host")
    return url.removesuffix("/")


def _identities(account: dict) -> tuple[str, str]:
    owner, bot = _required(account.get("user_id")), _required(account.get("bot_id"))
    if not re.fullmatch(r"[\w.-]+@im\.wechat", owner, re.ASCII) or not re.fullmatch(
        r"[\w.-]+@im\.bot", bot, re.ASCII
    ):
        raise ILinkError("Unverified personal iLink identity")
    return owner, bot


def _reply_envelope(account, sender, context, client_id, run_id):
    owner, _ = _identities(account)
    if sender != owner:
        raise ILinkError("Recipient is not the connected owner")
    msg = {
        "from_user_id": "",
        "to_user_id": owner,
        "client_id": _required(client_id),
        "message_type": 2,
        "message_state": 2,
        "context_token": _required(context),
    }
    if run_id is not None:
        try:
            if not isinstance(run_id, str) or len(run_id) != 36 or str(UUID(run_id)) != run_id:
                raise ValueError
        except ValueError:
            raise ILinkError("Invalid iLink run identifier") from None
        msg["run_id"] = run_id
    return msg


def _personal_text(
    msg: object, owner: str, bot: str, *, media: bool = False, native_voice: bool = False, batch=None
) -> dict | None:
    """Validate the sender and entire envelope before retaining any references."""
    if not isinstance(msg, dict) or msg.get("from_user_id") != owner:
        return None
    if msg.get("to_user_id") not in (None, "", bot) or msg.get("message_type") != 1:
        return None
    if any(msg.get(k) for k in ("group_id", "room_id", "chatroom_id", "is_group", "delete_time_ms")):
        return None
    state = msg.get("message_state")
    if state is not None and (type(state) is not int or state not in (0, 1, 2)):
        return None
    if msg.get("ref_msg") is not None:
        return None
    items = msg.get("item_list")
    if not isinstance(items, list) or not items:
        return None
    if any(
        not isinstance(item, dict)
        or item.get("delete_time_ms")
        or type(item.get("is_completed", True)) is not bool
        for item in items
    ):
        return None
    has_media = media and any(item.get("type") in (2, 3, 4, 5) for item in items)
    if not has_media and (len(items) != 1 or items[0].get("type") != 1):
        return None
    # A fresh cursor or a restart can deliver a backlog. Use creation time
    # (never last update time) when supplied on the envelope or its text item.
    sent = None
    for obj in (msg, *items):
        stamp = obj.get("create_time_ms")
        if stamp is None:
            continue
        if type(stamp) not in (int, str) or not re.fullmatch(r"[0-9]{1,20}", str(stamp)):
            return None
        if int(stamp) < time_ns() // 1_000_000 - _MAX_AGE_MS:
            return None
        sent = int(stamp) if sent is None else min(sent, int(stamp))
    context = msg.get("context_token")
    if not _valid_unicode(context) or not context.strip():
        return None
    # The wire ID is uint64. Python's JSON decoder preserves all its digits.
    mid = msg.get("message_id")
    if mid in (None, ""):
        mid = next((item.get("msg_id") for item in items if item.get("msg_id") not in (None, "")), None)
    if type(mid) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(mid)):
        return None
    if media:
        media_diagnostics.observe_files(msg)
    # Check all original timestamps and owner fields before considering a
    # complete rendition alongside an empty file card in this same message.
    original = items
    quoted_file = False
    lookup = None
    if state == 1 or any(item.get("is_completed") is False for item in items):
        if not has_media:
            return None
        items = file_references.completed_sibling(original, mid) if state == 2 else None
        if not items:
            observed = file_references.single_document(original[0], mid) if len(original) == 1 else None
            file_references.report_ingress(
                original,
                "unfinished_message" if state == 1 else "unfinished_item",
                batch=batch,
                identity=observed,
            )
            return None
    elif media:
        items = file_references.prefer_complete(items, mid)
    if media and len(items) == 1 and items[0].get("ref_msg") is not None:
        quote = file_references.unpack_quote(items[0])
        if quote is None:
            file_references.report_shape(original, "unsupported_quote")
            return None
        items, lookup = quote
        quoted_file = True
        has_media = lookup is None
    if any(item.get("ref_msg") is not None for item in items):
        if not media:
            return None
        file_references.report_shape(original, "mixed_quote")
        question = file_references.unresolved_pair(items, mid)
        if not question:
            return None
        # An empty lookup always produces a local explanation. Never use
        # another pending document to fill an incomplete mixed quote.
        items, lookup, has_media = question, {"ids": []}, False
    result = {"id": str(mid), "sender": owner, "context": context}
    if sent is not None:
        result["sent_ms"] = sent
    if has_media:
        result.update(weixin_media.parse_media(items, native_voice=native_voice))
        outcome = "ready"
        if result.get("media_error"):
            outcome = "rejected"
            file_references.report_shape(original, "unusable")
        elif len(original) > 1 and (len(items) < len(original) or quoted_file):
            outcome = "complete_variant"
            file_references.report_shape(original, "complete_variant")
        if (
            not quoted_file
            and len(items) == 1
            and (result.get("attachments") or result.get("missing_reference"))
        ):
            identity = file_references.single_document(items[0], mid)
            if identity:
                result["document_identity"] = identity
        if quoted_file:
            if result.get("attachments") and not attachments.is_recoverable(result["attachments"][0]):
                return None
            result["quoted_file"] = True
        file_references.report_ingress(
            items, outcome, batch=batch, identity=result.get("document_identity")
        )
    else:
        content = items[0].get("text_item")
        text = content.get("text") if isinstance(content, dict) else None
        if not _valid_unicode(text) or not text.strip():
            return None
        result["text"] = text
        if lookup is not None:
            result["file_lookup"] = lookup
    return result


class ILink:
    def __init__(self, client: httpx.AsyncClient, *, media: bool = False):
        self.client = client
        self.media = media
        self.native_voice = False
        self._redirect: tuple[str, str] | None = None

    async def _request(
        self,
        endpoint: str,
        *,
        origin: str = _BASE,
        params: dict | None = None,
        body: dict | None = None,
        token: str | None = None,
        timeout: int = 15,
        image_ack: bool = False,
    ) -> dict:
        headers = _HEADERS.copy()
        if body is not None:
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["X-WECHAT-UIN"] = base64.b64encode(str(secrets.randbits(32)).encode()).decode()
        if token is not None:
            headers["Authorization"] = "Bearer " + _required(token)
        try:
            # Construct separately so a shared HTTPX client cannot add default
            # cookies, query parameters, bearer credentials or redirects.
            request = httpx.Request(
                "GET" if body is None else "POST",
                f"{_origin(origin)}/ilink/bot/{endpoint}",
                params=params,
                headers=headers,
                json=body,
                extensions={"timeout": httpx.Timeout(timeout, connect=8).as_dict()},
            )
            if image_ack:
                response = await weixin_upload.ack(self.client, request)
            else:
                response = await self.client.send(request, auth=None, follow_redirects=False)
            if token and response.status_code == 401:
                raise SessionExpired("iLink login expired")
            if endpoint == "get_qrcode_status" and response.is_server_error:
                raise PairingError("network_error")
            if not response.is_success:
                raise ILinkError(f"iLink HTTP {response.status_code}")
            # The optional typing endpoint need not return a JSON acknowledgement.
            # A real message still requires an unambiguous response.
            if endpoint == "sendtyping" and not response.content.strip():
                return {}
            data = (
                response.json(object_pairs_hook=_ack_object)
                if endpoint == "sendmessage"
                else response.json()
            )
        except httpx.ReadTimeout:
            if endpoint == "getupdates":
                return {}
            if endpoint == "get_qrcode_status":
                return {"status": "wait"}
            raise ILinkError("iLink request timed out") from None
        except (
            httpx.NetworkError,
            httpx.TimeoutException,
            httpx.RemoteProtocolError,
            httpx.ProxyError,
            OSError,
        ):
            if endpoint == "get_qrcode_status":
                raise PairingError("network_error") from None
            raise ILinkError("iLink request or decoding failed") from None
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RecursionError, RuntimeError):
            raise ILinkError("iLink request or decoding failed") from None
        if not isinstance(data, dict):
            raise ILinkError("Invalid iLink response")
        codes = (data.get("ret", 0), data.get("errcode", 0))
        if any(code in (-14, "-14") for code in codes):
            raise SessionExpired("iLink login expired")
        if endpoint == "sendmessage":
            _check_send_ack(data, (body or {}).get("msg", {}).get("client_id"))
        elif any(code not in (0, "0") for code in codes):
            raise ILinkError("iLink rejected request")
        return data

    async def qr(self) -> dict:
        """Return raw QR content. Only render it locally to the authenticated operator."""
        data = await self._request(
            "get_bot_qrcode", params={"bot_type": "3"}, body={"local_token_list": []}
        )
        self._redirect = None
        return {"code": _required(data.get("qrcode")), "url": _required(data.get("qrcode_img_content"))}

    async def status(self, code: str, verify_code: str | None = None) -> dict:
        """Poll once. If challenged, supply the phone's digits on the next call."""
        origin = self._redirect[1] if self._redirect and self._redirect[0] == code else _BASE
        try:
            params = {"qrcode": _required(code)}
            if verify_code is not None:
                if not re.fullmatch(r"[0-9]{1,16}", _required(verify_code)):
                    raise PairingError("invalid_response")
                params["verify_code"] = verify_code
            data = await self._request("get_qrcode_status", origin=origin, params=params, timeout=35)
            state = _required(data.get("status"))
        except PairingError:
            raise
        except ILinkError:
            raise PairingError("invalid_response") from None
        if state == "scaned_but_redirect":
            # The provider can omit this hint. Continue on the same verified host in that case.
            host = data.get("redirect_host")
            if host not in (None, ""):
                try:
                    self._redirect = (code, _origin("https://" + _required(host)))
                except ILinkError:
                    raise PairingError("invalid_host") from None
            return {"status": "scanned"}
        if state == "scaned":
            state = "scanned"
        if state == "confirmed_but_need_verifycode":
            state = "need_verifycode"
        if state in _QR_STATUSES:
            if state not in {"wait", "scanned", "need_verifycode"}:
                self._redirect = None
            return {"status": state}
        if state != "confirmed":
            raise PairingError("invalid_response")
        self._redirect = None
        try:
            token = _required(data.get("bot_token"))
        except ILinkError:
            raise PairingError("missing_token") from None
        base = data.get("baseurl")
        try:
            base_url = _origin(origin if base in (None, "") else base)
        except ILinkError:
            raise PairingError("invalid_host") from None
        account = {
            "status": "confirmed",
            "token": token,
            "bot_id": data.get("ilink_bot_id"),
            "user_id": data.get("ilink_user_id"),
            "base_url": base_url,
        }
        try:
            _identities(account)
        except ILinkError:
            raise PairingError("identity_error") from None
        return account

    async def poll(self, account: dict, cursor: str) -> tuple[str, list[dict]]:
        owner, bot = _identities(account)
        data = await self._request(
            "getupdates",
            origin=account.get("base_url"),
            token=_required(account.get("token")),
            body={"get_updates_buf": cursor, "base_info": _BASE_INFO},
            timeout=35,
        )
        next_cursor = data.get("get_updates_buf") or cursor
        messages = data.get("msgs", [])
        if not _valid_unicode(next_cursor) or not isinstance(messages, list):
            raise ILinkError("Invalid iLink updates")
        # Per-response diagnostics only. No identifier or observation survives this poll.
        batch = {}
        return next_cursor, [
            item
            for msg in messages
            if (
                item := _personal_text(
                    msg, owner, bot, media=self.media, native_voice=self.native_voice, batch=batch
                )
            )
        ]

    async def download_media(self, attachment: dict, limit: int = MAX_DOCUMENT_BYTES) -> bytes:
        if not self.media:
            raise ILinkError("Media disabled")
        try:
            return await weixin_media.download(self.client, attachment, limit)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError, OSError):
            raise ILinkError("Media unavailable") from None

    async def typing_ticket(self, account: dict, context: str) -> str | None:
        """Get a transient indicator ticket for the owner. Never cache it on the adapter."""
        try:
            owner, _ = _identities(account)
            async with asyncio.timeout(_TYPING_TIMEOUT):
                config = await self._request(
                    "getconfig",
                    origin=account.get("base_url"),
                    token=_required(account.get("token")),
                    body={
                        "ilink_user_id": owner,
                        "context_token": _required(context),
                        "base_info": _BASE_INFO,
                    },
                    timeout=_TYPING_TIMEOUT,
                )
        except (ILinkError, TimeoutError):
            return None
        ticket = config.get("typing_ticket")
        return ticket if isinstance(ticket, str) and _TICKET.fullmatch(ticket) else None

    async def typing(self, account: dict, ticket: str, active: bool) -> bool:
        """Report API acceptance only. The client decides whether to show the indicator."""
        if type(active) is not bool or not isinstance(ticket, str) or not _TICKET.fullmatch(ticket):
            return False
        try:
            owner, _ = _identities(account)
            async with asyncio.timeout(_TYPING_TIMEOUT):
                await self._request(
                    "sendtyping",
                    origin=account.get("base_url"),
                    token=_required(account.get("token")),
                    body={
                        "ilink_user_id": owner,
                        "typing_ticket": ticket,
                        "status": 1 if active else 2,
                        "base_info": _BASE_INFO,
                    },
                    timeout=_TYPING_TIMEOUT,
                )
            return True
        except (ILinkError, TimeoutError):
            # Only normal polling and message delivery may change the connection state.
            return False

    async def send(
        self,
        account: dict,
        sender: str,
        context: str,
        text: str,
        client_id: str,
        *,
        run_id: str | None = None,
    ) -> None:
        """Reply only to the owner. Success indicates API acceptance, not phone delivery."""
        msg = _reply_envelope(account, sender, context, client_id, run_id)
        msg["item_list"] = [{"type": 1, "text_item": {"text": _required(text)}}]
        await self._request(
            "sendmessage",
            origin=account.get("base_url"),
            token=_required(account.get("token")),
            body={"msg": msg, "base_info": _BASE_INFO},
        )

    async def send_image(
        self,
        account: dict,
        sender: str,
        context: str,
        jpeg: bytes,
        client_id: str,
        *,
        run_id: str,
    ) -> None:
        """Upload and send one sanitized JPEG to the bound owner, with no retries."""
        await self._send_media(account, sender, context, jpeg, client_id, run_id)

    async def send_office(self, account, sender, context, filename, body, client_id, *, run_id):
        if not weixin_upload.office_name(filename):
            raise ILinkError("Invalid file name")
        await self.send_file(account, sender, context, filename, body, client_id, run_id=run_id)

    async def send_file(self, account, sender, context, filename, body, client_id, *, run_id):
        """Send an offline-validated result to the bound owner as a file, never as a voice note."""
        if not weixin_upload.file_name(filename):
            raise ILinkError("Invalid file name")
        await self._send_media(account, sender, context, body, client_id, run_id, filename=filename)

    async def _send_media(self, account, sender, context, body, client_id, run_id, *, filename=None):
        if not self.media:
            raise ILinkError("Media disabled")
        msg = _reply_envelope(account, sender, context, client_id, _required(run_id))
        origin = _origin(account.get("base_url"))
        token = _required(account.get("token"))
        try:
            async with asyncio.timeout(135 if filename else _IMAGE_TIMEOUT):
                if filename:
                    fields, encrypted = weixin_upload.prepare_file(msg["to_user_id"], filename, body)
                else:
                    fields, encrypted = weixin_upload.prepare(msg["to_user_id"], body)
                config = await self._request(
                    "getuploadurl",
                    origin=origin,
                    token=token,
                    body={**fields, "base_info": _BASE_INFO},
                    image_ack=True,
                )
                item = await weixin_upload.upload(self.client, config, fields, encrypted, filename=filename)
                msg["item_list"] = [item]
                await self._request(
                    "sendmessage",
                    origin=origin,
                    token=token,
                    body={"msg": msg, "base_info": _BASE_INFO},
                    image_ack=True,
                )
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError, OSError):
            raise ILinkError(
                "File delivery unavailable" if filename else "Image delivery unavailable"
            ) from None
