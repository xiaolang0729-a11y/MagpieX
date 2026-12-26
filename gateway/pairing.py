"""An expiring Weixin login survives browser suspension, never a change of owner."""

import asyncio

from . import store as storage
from .ilink import ILinkError, PairingError
from .store import StateError

POLL_INTERVAL = 1.0
PAIR_SECONDS = 300
_ACTIVE = {"wait", "scanned", "retrying", "checking", "need_verifycode"}


class Pairing:
    def __init__(self, gateway, background):
        self.gateway = gateway
        self.background = background
        self.task = None
        self.session = None
        self.state = "idle"
        self.expires = 0
        self.checks = 0

    def _finish(self, state):
        self.state = state
        self.session = None

    def _current(self, session):
        if not session or session is not self.session:
            return False
        gw = self.gateway
        if storage.now() >= self.expires:
            self._finish("expired")
        elif session["generation"] != gw.generation or not (
            session["first"] or gw.direct or gw.store.stats()["subscriptions"]
        ):
            self._finish("route_changed")
        return self.session is session

    def snapshot(self):
        self._current(self.session)
        return {"status": self.state, "expires": self.expires}

    @property
    def active(self):
        return self._current(self.session)

    async def reset(self):
        self._finish("idle")
        self.expires = self.checks = 0
        task, self.task = self.task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def start(self, code, first, *, reconnect=False):
        self.session = {
            "code": code,
            "generation": self.gateway.generation,
            "first": first,
            "reconnect": reconnect,
        }
        self.state = "wait"
        self.expires = storage.now() + PAIR_SECONDS
        self.checks = 0
        if self.background:
            self.task = asyncio.create_task(self._poll(self.session))

    async def status(self, verification=None):
        if not self.active:
            return self.state if self.state != "idle" else "expired"
        if verification is not None:
            if self.state != "need_verifycode" or (self.task and not self.task.done()):
                raise StateError("目前无需配对码，或已在核对中。")
            self.state = "checking"
            if self.background:
                self.task = asyncio.create_task(self._poll(self.session, verification))
        if not self.background and self.state != "need_verifycode":
            await self._check(self.session, verification)
        return self.state

    async def _check(self, session, verification):
        if not self._current(session):
            return
        gw = self.gateway
        self.checks += 1
        try:
            account = await gw.ilink.status(session["code"], verification)
        except ILinkError as exc:
            if self._current(session):
                reason = exc.reason if isinstance(exc, PairingError) else "network_error"
                if reason == "network_error":
                    self.state = "retrying"
                else:
                    self._finish(reason)
            return
        if not self._current(session):
            return
        state = account["status"]
        if state == "confirmed":
            # No suspension point between the generation check and binding.
            if session["reconnect"]:
                if gw.poll_state != "expired":
                    self._finish("route_changed")
                    return
                try:
                    gw.store.renew(account)
                except StateError:
                    self._finish("different_owner")
                    return
            elif gw.store.get("account"):
                self._finish("route_changed")
                return
            else:
                gw.store.bind(account)
            gw.revoke_media()
            gw.generation += 1
            gw.poll_state = "waiting"
            gw.wake()
        if state in _ACTIVE:
            self.state = state
        else:
            self._finish(state)

    async def _poll(self, session, verification=None):
        # Only this worker contacts iLink, even when several tabs poll the dashboard.
        failures = 0
        try:
            async with asyncio.timeout(max(0, self.expires - storage.now())):
                while self._current(session):
                    await self._check(session, verification)
                    # Never retry a possibly accepted PIN. Wait for an explicit challenge.
                    verification = None
                    if not self._current(session) or self.state == "need_verifycode":
                        return
                    failures = failures + 1 if self.state == "retrying" else 0
                    if failures >= 5:
                        self._finish("network_error")
                        return
                    await asyncio.sleep(min(10, POLL_INTERVAL * (2**failures)))
        except TimeoutError:
            if self.session is session:
                self._finish("expired")
        except Exception:  # noqa: BLE001 - Do not leak an untrusted exception from a background task.
            # Do not log untrusted error text, which might include a login URL or code.
            if self.session is session:
                self._finish("invalid_response")
