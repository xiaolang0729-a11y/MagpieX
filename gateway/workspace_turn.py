"""One optional, origin-bound workspace exchange for an active owner request."""

import json
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256

from cryptography.exceptions import InvalidSignature
from fastapi.responses import JSONResponse, Response

from .av_transfer import BATCH

_PATH = "/av/turn"
_AUTH = re.compile(r"(probe|open|read)\.([0-9]{10})\.([a-f0-9]{32})\.(-|[a-f0-9]{64})\.([a-f0-9]{128})")
_NO_STORE = {"Cache-Control": "private, no-store"}
_FIELDS = ("number", "format", "image_numbers", "content", "native_voice")


@dataclass(repr=False)
class OwnerTurn:
    generation: int
    task: str
    expires: float
    digest: str = ""
    ticket: str = ""
    valid_until: float = 0
    payload: bytes = b""
    started: bool = False
    claimed: bool = False

    def prepare(self, text, parts, task, av, voice):
        """Freeze only normalized previews, never a chat envelope, URI or raw file."""
        if self.digest or task != self.task or not BATCH.fullmatch(task):
            raise ValueError("Invalid owner turn")
        previews = [{k: p[k] for k in _FIELDS if k in p} for p in parts or ()]
        self.payload = json.dumps(
            {"task": task, "av": av, "voice": voice, "attachments": previews},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        visible = ("【微信】" + ("" if voice else text)).encode()
        self.digest = sha256(visible).hexdigest()
        return visible

    def close(self):
        self.started = False
        self.ticket = self.digest = ""
        self.payload = b""


class WorkspaceTurns:
    def __init__(self, origin, pairing):
        self.origin = origin
        self.pairing = pairing
        self.active = None
        self.nonces = {}

    @contextmanager
    def bind(self, generation, task):
        if self.active is not None:
            raise RuntimeError("Another owner turn is active")
        turn = OwnerTurn(generation, task, time.monotonic() + 600)
        self.active = turn
        try:
            yield turn
        finally:
            turn.close()
            if self.active is turn:
                self.active = None

    def revoke(self):
        if self.active:
            self.active.close()
            self.active = None

    def _verify(self, request):
        # The same public workspace key supports several independent protocols.
        # Include the origin and operation in the signed bytes. Never use Host.
        h = request.headers
        if (
            request.method != "POST"
            or request.scope["path"] != _PATH
            or request.scope.get("query_string")
            or h.getlist("content-length") != ["0"]
            or len(h.getlist("x-magpiex-turn")) != 1
            or any(
                k in h
                for k in (
                    "cookie",
                    "authorization",
                    "origin",
                    "content-encoding",
                    "transfer-encoding",
                    "x-bd-av",
                    "x-bd-office",
                    "x-bd-image",
                )
            )
        ):
            return None
        fields = _AUTH.fullmatch(h["x-magpiex-turn"])
        if not fields:
            return None
        action, stamp, token, digest, signature = fields.groups()
        if (action == "probe") != (digest == "-") or abs(int(stamp) - time.time()) > 60:
            return None
        signed = (
            f"MagpieX-Turn/1 POST {self.origin}{_PATH} {self.pairing.target} "
            f"{action} {stamp} {token} {digest}"
        )
        try:
            self.pairing.public.verify(bytes.fromhex(signature), signed.encode("ascii"))
        except InvalidSignature:
            return None
        if action != "read":
            # A read consumes a server ticket. Probe/open use caller nonces, kept
            # past the entire accepted timestamp window, even across turns.
            now = time.monotonic()
            self.nonces = {k: v for k, v in self.nonces.items() if now < v}
            if token in self.nonces or len(self.nonces) >= 512:
                return None
            self.nonces[token] = now + 121
        return action, token, digest

    def exchange(self, request, gateway):
        """Runs without yielding on the single gateway event loop."""
        auth = self._verify(request)
        if not auth:
            return Response(status_code=403, headers=_NO_STORE)
        action, token, digest = auth
        if action == "probe":
            return Response(status_code=204, headers=_NO_STORE)
        turn, now = self.active, time.monotonic()
        if (
            not turn
            or not turn.started
            or turn.claimed
            or not turn.payload
            or now >= turn.expires
            or gateway.generation != turn.generation
            or gateway.poll_state in {"offline", "expired"}
            or not gateway.device
            or gateway.device.state != "signed_in"
            or not gateway.cloud
            or not gateway.cloud.owner_turns
            or gateway.cloud.target != self.pairing.target
            or not secrets.compare_digest(digest, turn.digest)
        ):
            return Response(status_code=410, headers=_NO_STORE)
        if action == "open":
            if turn.ticket and now < turn.valid_until:
                return Response(status_code=409, headers=_NO_STORE)
            turn.ticket = secrets.token_hex(16)
            turn.valid_until = min(turn.expires, now + 30)
            return JSONResponse({"ticket": turn.ticket}, headers=_NO_STORE)
        if now >= turn.valid_until or not secrets.compare_digest(token, turn.ticket):
            return Response(status_code=410, headers=_NO_STORE)
        result = turn.payload
        turn.claimed = True
        turn.close()
        return Response(result, media_type="application/json", headers=_NO_STORE)
