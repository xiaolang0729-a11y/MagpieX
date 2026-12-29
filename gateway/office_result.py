"""One validated file from the paired workspace, only during its active owner turn."""

import asyncio
import os
import re
import sys
import time
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.responses import Response
from starlette.requests import ClientDisconnect

from .result_formats import MAX_FILE, file_name, plausible_file

WORKER = Path(__file__).resolve().with_name("office_worker.py")
_HEADER = re.compile(r"(?:probe|[a-f0-9]{32})\.[0-9]{10}\.[a-f0-9]{32}\.[a-f0-9]{64}\.[a-f0-9]{128}")


@dataclass
class _Slot:
    batch: str
    generation: int
    deadline: float
    claimed: bool = False
    office: tuple[str, bytes] | None = None


def _response(status):
    return Response(status_code=status, headers={"Cache-Control": "private, no-store"})


async def validated(filename, raw):
    """Keep decoders and document parsers outside the gateway process."""
    if not plausible_file(filename, raw):
        return False
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-B",
        str(WORKER),
        filename.rsplit(".", 1)[1],
        cwd="/",
        env={"LANG": "C.UTF-8", "PATH": os.defpath, "HOME": "/nonexistent"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(15):
            await proc.communicate(raw)
            return proc.returncode == 0
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


class OfficeResult:
    def __init__(self, target: str, public: bytes):
        self.target = target
        self.public = Ed25519PublicKey.from_public_bytes(public)
        self.current: _Slot | None = None
        self._receiving = False

    @property
    def office(self):
        return self.current.office if self.current else None

    @contextmanager
    def open(self, generation: int, batch: str):
        if self.current or not re.fullmatch(r"[a-f0-9]{32}", batch):
            raise RuntimeError("Office result slot unavailable")
        slot = _Slot(batch, generation, time.monotonic() + 600)
        self.current = slot
        try:
            yield slot.batch
        finally:
            slot.office = None
            if self.current is slot:
                self.current = None

    def _authorize(self, request):
        h = request.headers
        if (
            request.method != "POST"
            or request.scope["path"] != "/av/office"
            or request.scope.get("query_string")
            or any(
                k in h
                for k in (
                    "origin",
                    "cookie",
                    "authorization",
                    "transfer-encoding",
                    "content-encoding",
                    "x-bd-image",
                )
            )
            or h.getlist("content-type") != ["application/octet-stream"]
            or len(h.getlist("content-length")) > 1
            or len(h.getlist("x-bd-office")) != 1
        ):
            return None
        fields = h["x-bd-office"]
        raw_length = h.get("content-length", "0")
        if not _HEADER.fullmatch(fields) or not re.fullmatch(r"0|[1-9][0-9]{0,7}", raw_length):
            return None
        batch, stamp, nonce, digest, signature = fields.split(".")
        length = int(raw_length)
        if abs(time.time() - int(stamp)) > 60 or length > MAX_FILE + 150:
            return None
        if batch == "probe":
            if length or digest != sha256(b"").hexdigest():
                return None
        elif not length:
            return None
        message = f"BDOFFICE1 POST /av/office {self.target} {batch} {stamp} {nonce} {length} {digest}"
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
        slot.claimed = self._receiving = True
        try:
            lock = getattr(gateway.cloud, "media_lock", None) or nullcontext()
            async with asyncio.timeout(min(60, slot.deadline - time.monotonic())), lock:
                if not valid():
                    return _response(410)
                raw = bytearray()
                async for chunk in request.stream():
                    if not valid():
                        return _response(410)
                    if len(raw) + len(chunk) > length:
                        return _response(400)
                    raw.extend(chunk)
                if len(raw) != length or sha256(raw).hexdigest() != digest:
                    return _response(400)
                split = raw.find(b"\n", 0, 150)
                if split <= 0 or not 0 < len(raw) - split - 1 <= MAX_FILE:
                    return _response(422)
                filename = raw[:split].decode("utf-8")
                if not file_name(filename):
                    return _response(422)
                content = memoryview(raw)[split + 1 :]
                if not await validated(filename, content):
                    return _response(422)
                if not valid():
                    return _response(410)
                slot.office = filename, bytes(content)
                return _response(204)
        except TimeoutError:
            return _response(408)
        except (ClientDisconnect, OSError, RuntimeError, ValueError):
            return _response(400)
        finally:
            self._receiving = False
