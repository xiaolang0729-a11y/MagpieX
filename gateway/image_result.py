"""One authenticated, memory-only generated image for the active owner turn."""

import asyncio
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.responses import Response
from starlette.requests import ClientDisconnect

from . import media_pipeline
from .attachments import MAX_FILE_BYTES

TTL = 600
RECEIVE_TIMEOUT = 35
_HEADER = re.compile(r"(?:probe|[a-f0-9]{32})\.[0-9]{10}\.[a-f0-9]{32}\.[a-f0-9]{64}\.[a-f0-9]{128}")


@dataclass
class _Slot:
    batch: str
    generation: int
    deadline: float
    claimed: bool = False
    jpeg: bytes | None = None


def _response(status):
    return Response(status_code=status, headers={"Cache-Control": "private, no-store"})


class ImageResult:
    def __init__(self, target: str, public: bytes):
        self.target = target
        self.public = Ed25519PublicKey.from_public_bytes(public)
        self.current: _Slot | None = None
        self._receiving = False

    @property
    def jpeg(self):
        return self.current.jpeg if self.current else None

    @contextmanager
    def open(self, generation: int):
        if self.current:
            raise RuntimeError("Image result slot already in use")
        slot = _Slot(secrets.token_hex(16), generation, time.monotonic() + TTL)
        self.current = slot
        try:
            yield slot.batch
        finally:
            slot.jpeg = None
            if self.current is slot:
                self.current = None

    def _authorize(self, request):
        # No query capabilities, cookies, browser submissions, redirects or implicit body transforms.
        h = request.headers
        if (
            request.method != "POST"
            or request.scope["path"] != "/av/result"
            or request.scope.get("query_string")
            or any(
                k in h
                for k in ("origin", "cookie", "authorization", "transfer-encoding", "content-encoding")
            )
            or h.getlist("content-type") != ["application/octet-stream"]
            or len(h.getlist("content-length")) > 1
            or len(h.getlist("x-bd-image")) != 1
        ):
            return None
        fields = h["x-bd-image"]
        raw_length = h.get("content-length", "0")
        if not _HEADER.fullmatch(fields) or not re.fullmatch(r"0|[1-9][0-9]{0,7}", raw_length):
            return None
        batch, stamp, nonce, digest, signature = fields.split(".")
        length = int(raw_length)
        if abs(time.time() - int(stamp)) > 60 or length > MAX_FILE_BYTES:
            return None
        if batch == "probe":
            if length or digest != sha256(b"").hexdigest():
                return None
        elif not length:
            return None
        message = f"BDIMAGE1 POST /av/result {self.target} {batch} {stamp} {nonce} {length} {digest}"
        try:
            self.public.verify(bytes.fromhex(signature), message.encode())
        except InvalidSignature:
            return None
        return batch, length, digest

    async def receive(self, request, gateway):
        verified = self._authorize(request)
        if not verified:
            return _response(403)
        batch, length, digest = verified
        if batch == "probe":
            # Pairing only. Reveal nothing about any current turn or login.
            return _response(204)
        slot = self.current
        if not slot or slot.batch != batch or slot.claimed or self._receiving:
            return _response(410)

        def valid():
            return (
                self.current is slot
                and gateway.generation == slot.generation
                and gateway.cloud.target == self.target
                and gateway.poll_state != "expired"
                and gateway.device.state == "signed_in"
                and time.monotonic() < slot.deadline
            )

        if not valid():
            return _response(410)
        # Claim synchronously before reading anything. A failed/ambiguous upload
        # also consumes the slot, so no second result can replace the first.
        slot.claimed = self._receiving = True
        try:
            async with asyncio.timeout(min(RECEIVE_TIMEOUT, slot.deadline - time.monotonic())):
                raw = bytearray()
                async for chunk in request.stream():
                    if not valid():
                        return _response(410)
                    if len(raw) + len(chunk) > length:
                        return _response(400)
                    raw.extend(chunk)
                if len(raw) != length or sha256(raw).hexdigest() != digest:
                    return _response(400)
                # Only the isolated decoder's metadata-free JPEG may reach Weixin.
                _, images = await media_pipeline.extract(raw, "image")
                if not valid():
                    return _response(410)
                if len(images) != 1:
                    return _response(422)
                slot.jpeg = images[0]
                return _response(204)
        except TimeoutError:
            return _response(408)
        except media_pipeline.MediaError:
            return _response(422)
        except (ClientDisconnect, OSError, RuntimeError, ValueError):
            return _response(400)
        finally:
            self._receiving = False
