"""One in-memory Weixin upload. See Tencent src/cdn/upload.ts and src/messaging/send.ts."""

import base64
import hashlib
import re
import secrets
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .result_formats import OFFICE, SMALL_FILE, file_name, plausible_file

CDN = "https://novac2c.cdn.weixin.qq.com/c2c/upload"
MAX_JPEG = 900 * 1024
MAX_OFFICE = SMALL_FILE
_TICKET = re.compile(r"[!-~]{1,8192}")
_QUERY = re.compile(r"(?:[A-Za-z0-9._~+!$'()*,:;=@/&-]|%[0-9A-Fa-f]{2})+")


async def ack(client: httpx.AsyncClient, request: httpx.Request) -> httpx.Response:
    """Bound both authenticated upload and media message acknowledgements."""
    request.headers["Accept-Encoding"] = "identity"
    response = await client.send(request, auth=None, follow_redirects=False, stream=True)
    try:
        if not response.is_success:
            return response  # Only the status is used on failure.
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > 64 * 1024:
                raise ValueError
            data.extend(chunk)
        return httpx.Response(response.status_code, content=bytes(data))
    finally:
        await response.aclose()


def prepare(owner: str, jpeg: bytes) -> tuple[dict, bytes]:
    # The isolated image pipeline performs decoding and sanitization. Never
    # interpret input as a path or URL, or run a decoder in the gateway.
    if (
        not isinstance(jpeg, bytes)
        or len(jpeg) > MAX_JPEG
        or not jpeg.startswith(b"\xff\xd8\xff")
        or not jpeg.endswith(b"\xff\xd9")
    ):
        raise ValueError
    return _prepare(owner, jpeg, 1)


def office_name(name):
    return file_name(name) and name.rsplit(".", 1)[1] in OFFICE


def prepare_office(owner: str, filename: str, body: bytes) -> tuple[dict, bytes]:
    if not office_name(filename):
        raise ValueError
    return prepare_file(owner, filename, body)


def prepare_file(owner: str, filename: str, body: bytes) -> tuple[dict, bytes]:
    # Files are fully validated offline before storage. Check the restored envelope
    # again here without opening containers or decoding media in the app process.
    if not isinstance(body, bytes) or not plausible_file(filename, body):
        raise ValueError
    return _prepare(owner, body, 3)


def _prepare(owner, payload, media_type):
    key = secrets.token_bytes(16)
    padder = padding.PKCS7(128).padder()
    cipher = Cipher(algorithms.AES128(key), modes.ECB()).encryptor()
    encrypted = cipher.update(padder.update(payload) + padder.finalize()) + cipher.finalize()
    return {
        "filekey": secrets.token_hex(16),
        "media_type": media_type,
        "to_user_id": owner,
        "rawsize": len(payload),
        "rawfilemd5": hashlib.md5(payload, usedforsecurity=False).hexdigest(),
        "filesize": len(encrypted),
        "no_need_thumb": True,
        "aeskey": key.hex(),
    }, encrypted


def _url(config: dict, filekey: str) -> str:
    full = config.get("upload_full_url")
    if full not in (None, ""):
        # Retain the original signed query but never accept a server-selected
        # origin, path, port, fragment, credentials or redirects.
        prefix = CDN + "?"
        if not isinstance(full, str) or len(full) > 25000 or not full.startswith(prefix):
            raise ValueError
        query = full[len(prefix) :]
        if not _QUERY.fullmatch(query):
            raise ValueError
        return prefix + query
    param = config.get("upload_param")
    if not isinstance(param, str) or not _TICKET.fullmatch(param):
        raise ValueError
    return f"{CDN}?encrypted_query_param={quote(param, safe='')}&filekey={filekey}"


async def upload(
    client: httpx.AsyncClient, config: dict, fields: dict, encrypted: bytes, *, filename: str | None = None
) -> dict:
    if (filename is None and fields["media_type"] != 1) or (
        filename is not None and (fields["media_type"] != 3 or not file_name(filename))
    ):
        raise ValueError
    # Build a fresh request. The authenticated iLink headers and the shared
    # client's defaults (cookies, query parameters, auth) must not reach the CDN.
    request = httpx.Request(
        "POST",
        _url(config, fields["filekey"]),
        content=encrypted,
        headers={"Content-Type": "application/octet-stream"},
        extensions={"timeout": httpx.Timeout(12, connect=6, write=90 if filename else 12).as_dict()},
    )
    response = await client.send(request, auth=None, follow_redirects=False, stream=True)
    try:
        tickets = response.headers.get_list("x-encrypted-param")
        if response.status_code != 200 or len(tickets) != 1 or not _TICKET.fullmatch(tickets[0]):
            raise ValueError
        # The official sender uses Base64 of the ASCII hex key.
        media = {
            "encrypt_query_param": tickets[0],
            "aes_key": base64.b64encode(fields["aeskey"].encode("ascii")).decode("ascii"),
            "encrypt_type": 1,
        }
        if filename is not None:
            return {
                "type": 4,
                "file_item": {"media": media, "file_name": filename, "len": str(fields["rawsize"])},
            }
        return {"type": 2, "image_item": {"media": media, "mid_size": len(encrypted)}}
    finally:
        # Only the response headers are needed, never buffer the CDN body.
        await response.aclose()
