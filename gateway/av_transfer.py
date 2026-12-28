"""Single-turn, single-use, receiver-authenticated media transfer. No URL capabilities."""

import json
import re
import secrets
import time
from contextlib import contextmanager
from hashlib import sha256

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi.responses import Response, StreamingResponse

from . import av_pair
from .attachments import MAX_BATCH_BYTES, MAX_FILE_BYTES, MAX_FILES

TTL = 300
BATCH = re.compile("[a-f0-9]{32}")
MEDIA = {"video", "mp3", "m4a", "wav"}


def paired(config, origin, target):
    public = av_pair.verification_key(config, origin, target)
    return Handoff(target, public) if public is not None else None


def header(batch, files):
    manifest = []
    total = previous = 0
    for number, kind, content in files:
        total += len(content)
        if not (
            previous < number <= MAX_FILES
            and kind in MEDIA
            and 0 < len(content) <= MAX_FILE_BYTES
            and total <= MAX_BATCH_BYTES
        ):
            raise ValueError
        previous = number
        manifest.append([number, kind, len(content), sha256(content).hexdigest()])
    if not manifest:
        raise ValueError
    return json.dumps([batch, manifest], separators=(",", ":")).encode() + b"\n"


class Handoff:
    def __init__(self, target, public):
        self.target = target
        self.public = Ed25519PublicKey.from_public_bytes(public)
        self.current = None
        self._active_batch = None
        self.delivered = None

    def revoke(self):
        # A claimed stream has already consumed current. Revoke its unsent bytes too.
        self._active_batch = None
        self.current = None

    @contextmanager
    def publish(self, files, generation):
        self.delivered = None
        batch = secrets.token_hex(16)
        self.current = (batch, generation, time.monotonic() + TTL, header(batch, files), files)
        self._active_batch = batch
        try:
            yield batch
        finally:
            self.revoke()

    def authorize(self, request):
        h = request.headers
        if (
            request.query_params
            or "origin" in h
            or "authorization" in h
            or "cookie" in h
            or h.get("content-length", "0") != "0"
            or "transfer-encoding" in h
        ):
            return None
        fields = h.get("x-bd-av", "")
        if not re.fullmatch(r"(?:probe|[a-f0-9]{32})\.[0-9]{10}\.[a-f0-9]{32}\.[a-f0-9]{128}", fields):
            return None
        batch, stamp, nonce, signature = fields.split(".")
        if abs(time.time() - int(stamp)) > 60:
            return None
        message = f"BDAV1 POST /av/pull {self.target} {batch} {stamp} {nonce}"
        try:
            self.public.verify(bytes.fromhex(signature), message.encode())
        except InvalidSignature:
            return None
        return batch

    def pull(self, request, gateway):
        batch = self.authorize(request)
        if not batch:
            return Response(status_code=403)
        if batch == "probe":
            # No account data or indication of a current batch.
            return Response(status_code=204)
        if not self.current or self.current[0] != batch:
            return Response(status_code=410)
        _, generation, deadline, prefix, files = self.current
        # No await between comparison and consume, even for parallel requests.
        self.current = None

        def valid():
            return (
                self._active_batch == batch
                and gateway.generation == generation
                and gateway.poll_state != "expired"
                and gateway.device.state == "signed_in"
                and time.monotonic() < deadline
            )

        if not valid():
            return Response(status_code=410)

        async def chunks():
            if not valid():
                return
            yield prefix
            for _, _, payload in files:
                for pos in range(0, len(payload), 65536):
                    if not valid():
                        return
                    yield payload[pos : pos + 65536]
            if valid():
                self.delivered = batch

        size = len(prefix) + sum(len(f[2]) for f in files)
        return StreamingResponse(
            chunks(),
            media_type="application/octet-stream",
            headers={"Content-Length": str(size), "Cache-Control": "private, no-store"},
        )
