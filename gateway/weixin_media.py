"""Restricted owner iLink attachments, following Tencent/openclaw-weixin.

See src/api/types.ts, src/auth/accounts.ts, src/media/media-download.ts and
src/cdn/{pic-decrypt,cdn-url}.ts. References (including CDN tickets and keys)
are private queue data, never paths, logs, user-facing data or model inputs.
"""

import asyncio
import base64
import re
from urllib.parse import unquote

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .native_voice import PCM_RATES

CDN = "https://novac2c.cdn.weixin.qq.com/c2c/download"
MAX_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS = 8
_TIMEOUT = 25
_KIND = {2: "image", 3: "voice", 4: "file", 5: "video"}
_HEX = re.compile(r"[a-fA-F0-9]{32}")
_INVALID = "附件信息不完整或格式不受支持，请重新发送。"
_TOO_LARGE = "单个附件不能超过 10 MiB，请压缩后重发。"
_NO_SPEECH = "微信没有提供这条语音的转写。请在微信里转成文字后发送。"
VOICE_QUERY = "请识别并处理我在最后一条微信语音里提出的请求。"
_BAD_VOICE = "无法单独识别这条微信语音。请单独发送 60 秒内的语音，或转成文字后发送。"


def _ticket(media: dict) -> str:
    # Keep only the opaque field. Construct all requests locally, including
    # after queue recovery. Never fetch a URL supplied in a message.
    param = media.get("encrypt_query_param")
    if param in (None, ""):
        url = media.get("full_url")
        prefix = CDN + "?encrypted_query_param="
        if not isinstance(url, str) or len(url) > 25_000 or not url.startswith(prefix):
            raise ValueError
        raw = url[len(prefix) :]
        if not re.fullmatch(r"(?:[A-Za-z0-9._~+!$'()*,:;=@/-]|%[0-9A-Fa-f]{2})+", raw):
            raise ValueError
        # A literal + belongs to the token; it is not a form-encoded space.
        param = unquote(raw, errors="strict")
    if not isinstance(param, str) or not re.fullmatch(r"[!-~]{1,8192}", param):
        raise ValueError
    return param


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


def _reference(kind: str, body: dict) -> dict:
    media = body.get("media")
    if not isinstance(media, dict):
        raise TypeError
    name = body.get("file_name", "") if kind == "file" else ""
    if (
        not isinstance(name, str)
        or len(name) > 255
        or re.search(r"[\\/\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", name)
        or name in (".", "..")
    ):
        raise ValueError
    declared = body.get("len") if kind == "file" else body.get("video_size")
    if declared not in (None, ""):
        if type(declared) not in (int, str) or not re.fullmatch(r"[0-9]{1,20}", str(declared)):
            raise ValueError
        if int(declared) > MAX_BYTES:
            raise OverflowError
    item = {"kind": kind, "name": name, "param": _ticket(media)}
    key = _key(kind, body, media)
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
    """One caption or Weixin transcription plus ordered references. All or none."""
    attachments = []
    text = ""
    spoken = False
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
    except OverflowError:
        return {"text": "", "media_error": _TOO_LARGE}
    except (TypeError, ValueError):
        # Some clients supply neither transcript nor usable CDN fields.
        # Never lose the explanation just because the audio ticket was absent.
        return {"text": "", "media_error": _NO_SPEECH if code == 3 else _INVALID}
    result = {"text": text, **({"attachments": attachments} if attachments else {})}
    if native_voice and spoken:
        result["voice_transcript"] = True
    return result


async def _plaintext(response: httpx.Response, limit: int, key: bytes | None) -> bytes:
    if (
        response.status_code != 200
        or response.headers.get("content-encoding", "identity").lower() != "identity"
    ):
        raise ValueError
    maximum = (limit // 16 + 1) * 16 if key else limit
    length = response.headers.get("content-length")
    if length is not None and (not re.fullmatch(r"[0-9]{1,20}", length) or not 0 < int(length) <= maximum):
        raise ValueError
    if key:
        # Wire format mandated by iLink, not used for local at-rest encryption.
        decryptor = Cipher(algorithms.AES128(key), modes.ECB()).decryptor()
        unpadder = padding.PKCS7(128).unpadder()
    result = bytearray()
    total = 0
    # Only identity encoding is accepted. Cap incoming bytes independently
    # of Content-Length and do not retain a second full ciphertext copy.
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > maximum:
            raise ValueError
        result.extend(unpadder.update(decryptor.update(chunk)) if key else chunk)
    if length is not None and total != int(length):
        raise ValueError
    if key:
        result.extend(unpadder.update(decryptor.finalize()) + unpadder.finalize())
    if not 0 < len(result) <= limit:
        raise ValueError
    return bytes(result)


async def download(client: httpx.AsyncClient, ref: dict, limit: int) -> bytes:
    """Revalidate a private reference just before downloading. Never follow redirects."""
    if not isinstance(ref, dict) or type(limit) is not int or limit < 1:
        raise ValueError
    kind = ref.get("kind")
    if kind not in _KIND.values():
        raise ValueError
    param = _ticket({"encrypt_query_param": ref.get("param")})
    key = None
    if "key" in ref or kind != "image":
        raw = ref.get("key")
        if not isinstance(raw, str) or not _HEX.fullmatch(raw):
            raise ValueError
        key = bytes.fromhex(raw)
    request = httpx.Request(
        "GET",
        CDN,
        params={"encrypted_query_param": param},
        headers={"Accept-Encoding": "identity"},
        extensions={"timeout": httpx.Timeout(10, connect=6).as_dict()},
    )
    async with asyncio.timeout(_TIMEOUT):
        response = await client.send(request, stream=True, follow_redirects=False, auth=None)
        try:
            return await _plaintext(response, min(limit, MAX_BYTES), key)
        finally:
            await response.aclose()
