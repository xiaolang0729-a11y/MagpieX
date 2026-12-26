"""One new Office result from the paired Cloud workspace to the active owner turn."""

import asyncio
import os
import re
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.responses import Response
from starlette.requests import ClientDisconnect

from .weixin_upload import MAX_OFFICE, office_name

OFFICE_PROMPT = """仅当本人要求制作 Word、Excel 或 PPT 时，可在新建的私有目录 /workspace/bd-office-@BATCH@（权限 700）生成并保存一个本轮新作品，限 8 MiB。文件名限 1 至 48 个汉字、字母、数字、下划线或短横线，以汉字或字母数字开头，扩展名限 .docx、.xlsx、.pptx。不要放其他文件、宏、外链、嵌入对象、凭据或私有素材。不要用旧文件、路径或链接代替作品。与图片二选一。仅在完成后通过 exec_command 原样运行一次以下命令，不改参数，等待完成。仅 OK 表示网关已接收，不代表微信已送达，失败时如实说明。
/usr/bin/python3 -I -B /workspace/.magpiex-av/submit_office.py @BATCH@
"""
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
    """Never parse the package or an embedded document in the gateway process."""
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
        if not _HEADER.fullmatch(fields) or not re.fullmatch(r"0|[1-9][0-9]{0,6}", raw_length):
            return None
        batch, stamp, nonce, digest, signature = fields.split(".")
        length = int(raw_length)
        if abs(time.time() - int(stamp)) > 60 or length > MAX_OFFICE + 150:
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
            async with asyncio.timeout(min(35, slot.deadline - time.monotonic())):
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
                if split <= 0 or not 0 < len(raw) - split - 1 <= MAX_OFFICE:
                    return _response(422)
                filename = raw[:split].decode("utf-8")
                if not office_name(filename):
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
