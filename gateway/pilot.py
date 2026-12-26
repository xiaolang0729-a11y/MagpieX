"""One expiring, fixed Weixin challenge. No general command or recipient selection."""

import json
import re
import secrets
import threading
import time

from . import store as storage
from .store import StateError, digest, new_id

_REQUEST = "只回复 7264"
_REPLY = "7264"


class Pilot:
    agent = "codex"

    def __init__(self, store, token_hash, expires):
        if not isinstance(token_hash, str) or not re.fullmatch("[0-9a-f]{64}", token_hash):
            raise ValueError("Invalid pilot token hash")
        if type(expires) is not int or not 0 < expires <= 253402300799:
            raise ValueError("Invalid pilot expiry in Unix seconds")
        self.store = store
        self.token_hash = token_hash
        self.expires = expires
        self.lock = threading.Lock()
        if storage.now() >= expires:
            return
        if store.active(self.agent) or store.get("cloud_route"):
            raise ValueError("验收不能占用已有的 /codex 路由。")
        with store.db:
            job = store.get("pilot_job", {})
            if job.get("token_hash") == token_hash:
                # No change to a token's deadline, and never reclaim a started send.
                if job.get("state") == "sending":
                    store.put("pilot_job", {**job, "state": "unknown"})
                return
            # Retain only token and source digests across a rotation or disconnect.
            seen = store.get("pilot_seen", {})
            if token_hash in seen:
                return
            seen[token_hash] = None
            store.put("pilot_seen", seen)
            store.put(
                "pilot_job",
                {
                    "state": "waiting",
                    "token_hash": token_hash,
                    "expires": expires,
                    "start_ms": time.time_ns() // 1_000_000,
                },
            )

    def _job(self, *, finishing=False):
        if not finishing and storage.now() >= self.expires:
            return {"state": "expired"}
        job = self.store.get("pilot_job", {})
        if job.get("token_hash") != self.token_hash or job.get("expires") != self.expires:
            return {"state": "disabled"}
        return job

    def authorized(self, token):
        return (
            isinstance(token, str)
            and bool(token)
            and token.isascii()
            and secrets.compare_digest(digest(token), self.token_hash)
            and self._job()["state"] not in {"expired", "disabled"}
        )

    def status(self):
        return {"state": self._job()["state"], "expires": self.expires}

    def _binding(self, account):
        return digest(json.dumps([account, self.store.get("bound_ms")], sort_keys=True))

    def enqueue(self, account, msg, text, source):
        """Use Store.receive's transaction so a cursor cannot advance without its job."""
        expected = "/codex " + _REQUEST
        if text != _REQUEST or msg.get("text", expected) != expected:
            return None
        job = self._job()
        if (
            job["state"] != "waiting"
            or not account
            or account != self.store.get("account")
            or not account.get("user_id")
            or not account.get("bot_id")
            or msg.get("sender") != account["user_id"]
            or msg.get("to_user_id", account["bot_id"]) != account["bot_id"]
            or msg.get("bot_id", account["bot_id"]) != account["bot_id"]
            or not isinstance(msg.get("context"), str)
            or not msg["context"].strip()
            or not source
        ):
            return None
        if "sent_ms" in msg:
            start = max(job["start_ms"], self.store.get("bound_ms", 0))
            if type(msg["sent_ms"]) is not int or not start <= msg["sent_ms"] < self.expires * 1000:
                return None
        seen = self.store.get("pilot_seen")
        if (
            source in seen.values()
            or self.store.db.execute(
                "SELECT 1 FROM jobs WHERE source=? UNION ALL SELECT 1 FROM cloud_jobs WHERE source=?",
                (source, source),
            ).fetchone()
        ):
            return None
        mid = new_id("pilot")
        seen[self.token_hash] = source
        self.store.put("pilot_seen", seen)
        self.store.put(
            "pilot_job",
            {
                **job,
                "id": mid,
                "state": "queued",
                "binding": self._binding(account),
                "context": msg["context"],
            },
        )
        return mid

    def claim(self):
        with self.lock, self.store.db:
            job = self._job()
            if job["state"] != "queued" or job["binding"] != self._binding(self.store.get("account")):
                return {}
            self.store.put("pilot_job", {**job, "state": "claimed"})
            return {"id": job["id"], "text": _REQUEST}

    def reserve_reply(self, mid, text):
        with self.lock, self.store.db:
            job = self._job()
            account = self.store.get("account")
            if (
                job["state"] != "claimed"
                or job["id"] != mid
                or text != _REPLY
                or not account
                or job["binding"] != self._binding(account)
            ):
                raise StateError("验收请求已失效或回复不匹配。")
            context = job.pop("context")
            self.store.put("pilot_job", {**job, "state": "sending"})
            return account, context, new_id("reply")

    def finish_reply(self, mid, success):
        with self.lock, self.store.db:
            # A send started before expiry can finish later. Record its outcome without reopening it.
            job = self._job(finishing=True)
            if job["state"] == "sending" and job["id"] == mid:
                self.store.put("pilot_job", {**job, "state": "replied" if success is True else "unknown"})
