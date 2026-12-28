"""Restricted owner iLink attachments, following Tencent/openclaw-weixin.

See src/api/types.ts, src/auth/accounts.ts, src/media/media-download.ts and
src/cdn/{pic-decrypt,cdn-url}.ts. References (including CDN tickets and keys)
are private queue data, never paths, logs, user-facing data or model inputs.
"""

import asyncio
import base64
import logging
import re
from io import BytesIO
from urllib.parse import unquote

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import attachments as limits
from .native_voice import PCM_RATES

CDN = "https://novac2c.cdn.weixin.qq.com/c2c/download"
MAX_BYTES = limits.MAX_FILE_BYTES
MAX_ATTACHMENTS = 8
_TIMEOUT = 25
_DOCUMENT_DEADLINE = 240
_BACKOFF = (0.25, 0.75)
_TRANSIENT = {408, 429, 500, 502, 503, 504}
_LOG = logging.getLogger(__name__)
_KIND = {2: "image", 3: "voice", 4: "file", 5: "video"}
_HEX = re.compile(r"[a-fA-F0-9]{32}")
_INVALID = "附件信息不完整或格式不受支持，未下载。请重新发送。"
_INVALID_FILE = "微信提供的附件信息不完整或无法识别，未下载。请先保存原件，再从「文件」App 分享给我。"
_PHOTO_CARD = "只收到图片文件卡片，缺少下载信息，尚未取得图片。可从微信「＋」→「照片」发送。"
_MISSING_DOWNLOAD = (
    "这条消息缺少附件下载信息，未取得文件。请保存原件后，在本聊天点「＋」→「文件」选本地文件发送。"
    "仍然失败时可发关键页截图。"
)
_TOO_LARGE = "单个附件不能超过 10 MiB，请压缩或拆分后重发。"
_NO_SPEECH = "微信没有提供这条语音的转写。请在微信里转成文字后发送。"
VOICE_QUERY = "请识别并处理我在最后一条微信语音里提出的请求。"
_BAD_VOICE = "无法单独识别这条微信语音。请单独发送 60 秒内的语音，或转成文字后发送。"


class _Issue(ValueError):
    """Only local reason codes. None means that a retry is not appropriate."""

    def __init__(self, reason, *, retry_after=None):
        self.reason = reason
        self.retry_after = retry_after
        super().__init__(reason)


def _parameter(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,8192}", value):
        raise _Issue("invalid_parameter")
    return value


def _url_parameter(url: str) -> str:
    # Extract one opaque field. Never forward a message URL, redirects or extra query fields.
    prefix = CDN + "?encrypted_query_param="
    if not isinstance(url, str) or len(url) > 25_000 or not url.startswith(prefix):
        raise _Issue("url_origin_or_path")
    raw = url[len(prefix) :]
    if not re.fullmatch(r"(?:[A-Za-z0-9._~+!$'()*,:;=@/-]|%[0-9A-Fa-f]{2})+", raw):
        raise _Issue("url_query")
    # Literal + belongs to the parameter. Decode only once, never as form data.
    return _parameter(unquote(raw, encoding="ascii", errors="strict"))


def _ticket(media: dict) -> str:
    # As in Tencent's adapter, prefer full_url over a potentially stale legacy field.
    # Independently validate the fallback; the request host and path never come from iLink.
    url = media.get("full_url")
    param = media.get("encrypt_query_param")
    if url not in (None, ""):
        try:
            return _url_parameter(url)
        except ValueError as exc:
            reason = exc.reason if isinstance(exc, _Issue) else "url_encoding"
            if param in (None, ""):
                raise _Issue(reason) from None
            fallback = _parameter(param)
            _LOG.warning("magpiex_media stage=metadata reason=%s action=fallback", reason)
            return fallback
    if param in (None, ""):
        raise _Issue("missing_reference")
    return _parameter(param)


def _key(kind: str, body: dict, media: dict) -> str | None:
    # Images may carry an explicit hex override or be plaintext. Other
    # media require base64 of either 16 raw bytes or 32 ASCII hex digits.
    if kind == "image" and body.get("aeskey") not in (None, ""):
        value = body["aeskey"]
        if not isinstance(value, str) or not _HEX.fullmatch(value):
            raise ValueError
        return value.lower()
    value = media.get("aes_key")
    if kind == "image" and value in (None, ""):
        return None
    if not isinstance(value, str) or len(value) not in (22, 24, 43, 44):
        raise ValueError
    raw = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
    if len(raw) == 16:
        return raw.hex()
    if len(raw) == 32 and _HEX.fullmatch(raw.decode("ascii")):
        return raw.decode("ascii").lower()
    raise ValueError


def matches_file_hint(media, ref):
    """Incomplete quoted fields can veto a cached reference, never supply any part of it."""
    try:
        if media.get("full_url") not in (None, "") and _url_parameter(media["full_url"]) != ref["param"]:
            return False
        param = media.get("encrypt_query_param")
        if param not in (None, "") and _parameter(param) != ref["param"]:
            return False
        if media.get("aes_key") not in (None, "") and _key("file", {}, media) != ref.get("key"):
            return False
    except ValueError:
        return False
    return True


def agrees_with_file(fragment, complete):
    """A partial pointer may veto the full item. Never download from the fragment."""
    if fragment in (None, {}):
        return True
    if not isinstance(fragment, dict) or fragment.keys() - {
        "full_url",
        "encrypt_query_param",
        "aes_key",
        "encrypt_type",
    }:
        return False
    if fragment.get("aes_key") and (fragment.get("full_url") or fragment.get("encrypt_query_param")):
        return False
    if "encrypt_type" in fragment and fragment["encrypt_type"] != complete["media"].get("encrypt_type"):
        return False
    try:
        ref = _reference("file", complete)
    except (ValueError, OverflowError, TypeError):
        return False
    return matches_file_hint(fragment, ref)


def _reference(kind: str, body: dict) -> dict:
    name = body.get("file_name", "") if kind == "file" else ""
    if (
        not isinstance(name, str)
        or len(name) > 255
        or re.search(r"[\\/\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", name)
        or name in (".", "..")
    ):
        raise _Issue("filename")
    declared = body.get("len") if kind == "file" else body.get("video_size")
    if declared not in (None, ""):
        if type(declared) not in (int, str) or not re.fullmatch(r"[0-9]{1,20}", str(declared)):
            raise _Issue("size_field")
        limit = limits.file_limit({"kind": kind, "name": name})
        # A card without a name cannot be classified or downloaded. Let its
        # owner supply the format on the upload page, within the document cap.
        if kind == "file" and not name and not body.get("media"):
            limit = limits.MAX_DOCUMENT_BYTES
        if int(declared) > limit:
            raise OverflowError(limit)
    # File cards may include a size even if no download reference was provided.
    # Check the declared limit first. Streamed bytes are still bounded separately.
    media = body.get("media")
    if "media" not in body:
        raise _Issue("missing_media")
    if media is None:
        raise _Issue("null_media")
    if not isinstance(media, dict):
        raise _Issue("media_shape")
    item = {"kind": kind, "name": name, "param": _ticket(media)}
    try:
        key = _key(kind, body, media)
    except ValueError:
        raise _Issue("key") from None
    if key is not None:
        item["key"] = key
    return item


def _voice_number(body, key):
    value = body.get(key)
    if value in (None, ""):
        return 0
    if type(value) not in (int, str) or not re.fullmatch("[0-9]{1,8}", str(value)):
        raise ValueError
    return int(value)


def parse_media(items: list[dict], *, native_voice=False) -> dict:
    result = _parse_media(items, native_voice=native_voice)
    if result.get("media_error") and 1 < len(items) <= limits.MAX_FILES:
        # An ordinary multi-file message may contain a single unavailable item.
        # Quoted, conflicting or captioned variants must never become a partial request.
        independent = _independent_files(items)
        if independent:
            result.update(independent)
    return result


def _independent_files(items):
    names, ids = set(), set()
    usable, problems = [], []
    for pos, item in enumerate(items, 1):
        if not isinstance(item, dict) or type(item.get("type")) is not int or item["type"] not in (2, 4, 5):
            return None
        body_key = _KIND[item["type"]] + "_item"
        if item.keys() - {"type", "msg_id", "create_time_ms", "update_time_ms", "is_completed", body_key}:
            return None
        if item.get("is_completed", True) is not True:
            return None
        if "msg_id" in item:
            ident = str(item["msg_id"])
            if not re.fullmatch(r"[1-9][0-9]{0,19}", ident) or ident in ids:
                return None
            ids.add(ident)
        if item["type"] == 4:
            body = item.get("file_item")
            name = body.get("file_name") if isinstance(body, dict) else None
            if not isinstance(name, str) or not name.strip() or name.strip().casefold() in names:
                return None
            names.add(name.strip().casefold())
        single = _parse_media([item])
        if single.get("attachments") and limits.format_for(single["attachments"][0]):
            usable.append(single["attachments"][0])
        else:
            reason = single.get("media_error", limits.UNSUPPORTED)
            problems.append(f"本条第 {pos} 件未加入。{reason}")
    return {"usable_refs": usable, "omissions": problems} if usable and problems else None


def _parse_media(items: list[dict], *, native_voice=False) -> dict:
    """One caption or Weixin transcription plus ordered references. All or none."""
    attachments = []
    text = ""
    spoken = False
    code = None
    try:
        for item in items:
            code = item.get("type")
            if type(code) is not int or (code != 1 and code not in _KIND):
                raise ValueError
            kind = "text" if code == 1 else _KIND[code]
            body = item.get(kind + "_item")
            if not isinstance(body, dict):
                raise TypeError
            if (
                code == 3
                and native_voice
                and (body.get("text") is None or isinstance(body["text"], str) and not body["text"].strip())
            ):
                # Only the standalone native message may act as a spoken question.
                # Quoted messages and non-owners have already been filtered by iLink.
                if len(items) != 1 or _voice_number(body, "playtime") > 60_000:
                    return {"text": "", "media_error": _BAD_VOICE}
                ref = _reference(kind, body)
                ref["native_voice"] = True
                if _voice_number(body, "encode_type") == 1:
                    rate = _voice_number(body, "sample_rate")
                    if rate in PCM_RATES and _voice_number(body, "bits_per_sample") == 16:
                        ref["pcm_rate"] = rate
                return {"text": VOICE_QUERY, "native_voice": True, "attachments": [ref]}
            if code == 1 or (code == 3 and body.get("text") not in (None, "")):
                value = body.get("text")
                if (
                    text
                    or not isinstance(value, str)
                    or not value.strip()
                    or re.search(r"[\ud800-\udfff]", value)
                ):
                    raise ValueError
                text = value
                spoken = code == 3
            else:
                if len(attachments) >= MAX_ATTACHMENTS:
                    raise ValueError
                attachments.append(_reference(kind, body))
    except OverflowError as exc:
        _LOG.warning("magpiex_media stage=metadata reason=oversize")
        if exc.args == (limits.MAX_DOCUMENT_BYTES,):
            return {
                "text": "",
                "media_error": f"单个文档不能超过 {limits.MAX_DOCUMENT_BYTES >> 20} MiB，请压缩或拆分后重发。",
            }
        return {"text": "", "media_error": _TOO_LARGE}
    except (TypeError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, _Issue) else "item_shape"
        if code == 4:
            # Only fixed labels and presence flags. No field values, filenames or URLs.
            fields = body if isinstance(body, dict) else {}
            _LOG.warning(
                "magpiex_media stage=metadata reason=%s kind=file has_length=%d has_name=%d has_media=%d "
                "has_digest=%d extra_fields=%d",
                reason,
                "len" in fields,
                "file_name" in fields,
                "media" in fields,
                "md5" in fields,
                bool(fields.keys() - {"media", "len", "file_name", "md5"}),
            )
            missing = reason in {"missing_media", "null_media", "missing_reference"}
            name = fields.get("file_name")
            photo = isinstance(name, str) and limits.format_for({"kind": "file", "name": name}) == "image"
            retry = (
                not isinstance(name, str)
                or not name
                or limits.format_for({"kind": "file", "name": name}) in limits.DOCS
            )
            return {
                "text": "",
                "media_error": (_PHOTO_CARD if photo else _MISSING_DOWNLOAD) if missing else _INVALID_FILE,
                **({"photo_card": True} if photo and missing and len(items) == 1 else {}),
                "document_retry": retry,
                "missing_reference": missing,
            }
        _LOG.warning("magpiex_media stage=metadata reason=%s", reason)
        # Some clients supply neither transcript nor usable CDN fields.
        # Never lose the explanation just because the audio ticket was absent.
        return {"text": "", "media_error": _NO_SPEECH if code == 3 else _INVALID}
    result = {"text": text, **({"attachments": attachments} if attachments else {})}
    if native_voice and spoken:
        result["voice_transcript"] = True
    return result


def _retry_after(response: httpx.Response) -> int | None:
    if response.status_code not in _TRANSIENT:
        return None
    # Do not retry earlier than requested. A long or ambiguous delay needs a new question.
    value = response.headers.get("retry-after", "0").strip()
    return int(value) if re.fullmatch("[0-2]", value) else None


async def _plaintext(response: httpx.Response, limit: int, key: bytes | None) -> bytes:
    if response.status_code != 200:
        raise _Issue(f"http_{response.status_code}", retry_after=_retry_after(response))
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise _Issue("encoding")
    maximum = (limit // 16 + 1) * 16 if key else limit
    length = response.headers.get("content-length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,20}", length) or not int(length):
            raise _Issue("content_length")
        if int(length) > maximum:
            raise _Issue("oversize")
    if key:
        # Wire format mandated by iLink, not used for local at-rest encryption.
        decryptor = Cipher(algorithms.AES128(key), modes.ECB()).decryptor()
        unpadder = padding.PKCS7(128).unpadder()
    result = BytesIO()
    total = 0
    # Only identity encoding is accepted. Cap incoming bytes independently
    # of Content-Length and do not retain a second full ciphertext copy.
    async for chunk in response.aiter_bytes(chunk_size=65536 if limit > MAX_BYTES else None):
        total += len(chunk)
        if total > maximum:
            raise _Issue("oversize")
        result.write(unpadder.update(decryptor.update(chunk)) if key else chunk)
    if length is not None and total != int(length):
        raise _Issue("content_length")
    if key:
        result.write(unpadder.update(decryptor.finalize()) + unpadder.finalize())
    if not 0 < result.tell() <= limit:
        raise _Issue("oversize" if result.tell() else "empty")
    return result.getvalue()


async def _fetch(client, param, limit, key):
    # Every attempt is independent, without inherited cookies, authentication or redirects.
    request = httpx.Request(
        "GET",
        CDN,
        params={"encrypted_query_param": param},
        headers={"Accept-Encoding": "identity"},
        extensions={"timeout": httpx.Timeout(30 if limit > MAX_BYTES else 10, connect=6).as_dict()},
    )
    response = await client.send(request, stream=True, follow_redirects=False, auth=None)
    try:
        return await _plaintext(response, limit, key)
    finally:
        await response.aclose()


async def _download(client, param, limit, key):
    for attempt in range(1, len(_BACKOFF) + 2):
        try:
            return await _fetch(client, param, limit, key)
        except _Issue as exc:
            reason, delay = exc.reason, exc.retry_after
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "network"
            delay = 0
        except (httpx.HTTPError, httpx.InvalidURL, OSError, RuntimeError):
            reason, delay = "transport", None
        except ValueError:
            reason, delay = "payload_validation", None

        # Log only fixed categories and counts. Do not retain exceptions or partial
        # response buffers through the sleep, and do not log transport messages.
        retry = delay is not None and attempt <= len(_BACKOFF)
        _LOG.warning(
            "magpiex_media stage=download reason=%s attempt=%d action=%s",
            reason,
            attempt,
            "retry" if retry else "stop",
        )
        if not retry:
            raise _Issue(reason)
        await asyncio.sleep(max(_BACKOFF[attempt - 1], delay))


async def download(client: httpx.AsyncClient, ref: dict, limit: int) -> bytes:
    """One overall deadline including all GET attempts, body reads and backoff."""
    try:
        if not isinstance(ref, dict) or type(limit) is not int or limit < 1:
            raise ValueError
        kind = ref.get("kind")
        if kind not in _KIND.values():
            raise ValueError
        param = _parameter(ref.get("param"))
        key = None
        if "key" in ref or kind != "image":
            raw = ref.get("key")
            if not isinstance(raw, str) or not _HEX.fullmatch(raw):
                raise ValueError
            key = bytes.fromhex(raw)
    except ValueError:
        _LOG.warning("magpiex_media stage=download reason=stored_reference action=stop")
        raise _Issue("stored_reference") from None
    try:
        limit = min(limit, limits.file_limit(ref))
        async with asyncio.timeout(_DOCUMENT_DEADLINE if limit > MAX_BYTES else _TIMEOUT):
            return await _download(client, param, limit, key)
    except TimeoutError:
        _LOG.warning("magpiex_media stage=download reason=deadline action=stop")
        raise
