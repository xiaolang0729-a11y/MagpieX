"""A background login continues without the operator's browser."""

import asyncio
import secrets
import time
from contextlib import contextmanager

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_ilink import CONFIRM

from gateway import pairing
from gateway.app import create_app
from gateway.store import digest, now

URL = "https://example.org"
QR = "/api/qr"
STATUS = QR + "/status"


@pytest.fixture
def session(tmp_path, monkeypatch):
    admin = secrets.token_urlsafe(32)
    pilot = secrets.token_hex(32)
    monkeypatch.setattr(pairing, "POLL_INTERVAL", 0.005)
    settings = {
        "GATEWAY_MODE": "live",
        "PUBLIC_URL": URL,
        "DATA_KEY": Fernet.generate_key().decode(),
        "ADMIN_KEY": admin,
        "STATE_DIR": str(tmp_path),
        "PILOT_TOKEN_SHA256": digest(pilot),
        "PILOT_EXPIRES": str(now() + 300),
    }

    @contextmanager
    def start(*results):
        calls = []

        async def fake(req):
            op = req.url.path.split("/")[-1]
            if op == "get_bot_qrcode":
                return httpx.Response(200, json={"qrcode": "qr-private", "qrcode_img_content": "test://qr"})
            if op == "getupdates":
                return httpx.Response(200, json={"ret": 0})
            assert op == "get_qrcode_status"
            calls.append(req.url.params.get("verify_code"))
            result = results[len(calls) - 1]
            if callable(result):
                result = await result()
            if isinstance(result, Exception):
                raise result
            return result if isinstance(result, httpx.Response) else httpx.Response(200, json=result)

        app = create_app(settings, transport=httpx.MockTransport(fake), workers=True)
        with TestClient(app, base_url=URL, headers={"Authorization": "Bearer " + admin}) as client:
            assert client.post(QR, json={}).is_success
            yield client, calls, {"Authorization": "Bearer " + pilot}

    return start


def wait_for(client, state):
    deadline = time.monotonic() + 3
    while True:
        snapshot = client.get("/api/status").json()
        if snapshot["pairing"]["status"] == state:
            return snapshot
        assert time.monotonic() < deadline, snapshot["pairing"]
        time.sleep(0.01)


def test_confirm_when_browser_has_left_and_keep_state_private(session):
    with session({"status": "wait"}, httpx.Response(524), {"status": "scaned"}, CONFIRM) as (
        client,
        calls,
        worker,
    ):
        # Browser issues no requests while the gateway contacts Weixin.
        end = time.monotonic() + 3
        while len(calls) < 4:
            assert time.monotonic() < end
            time.sleep(0.01)
        snapshot = wait_for(client, "confirmed")
        assert snapshot["bound"] and snapshot["server_now"]
        for _ in range(3):
            assert client.post(STATUS, json={}).json() == {"status": "confirmed"}
        assert len(calls) == 4
        response = client.get("/api/pilot/diagnostic", headers=worker)
        assert set(response.json()) == {"pairing", "checks", "bound", "poll", "last_poll"}
        assert response.json()["checks"] == 4
        assert client.get("/api/pilot/diagnostic").status_code == 401
        for secret in ("qr-private", "test-token", CONFIRM["ilink_bot_id"], CONFIRM["ilink_user_id"]):
            assert secret not in response.text and secret not in str(snapshot)


def test_paused_for_pin_and_submit_once(session):
    with session({"status": "need_verifycode"}, {"status": "wait"}, CONFIRM) as (client, calls, _):
        assert not wait_for(client, "need_verifycode")["bound"]
        assert client.post(QR, json={}).status_code == 409
        assert client.post(STATUS, json={}).json() == {"status": "need_verifycode"}
        assert calls == [None]
        assert client.post(STATUS, json={"verify_code": "045"}).json() == {"status": "checking"}
        assert wait_for(client, "confirmed")["bound"]
        assert calls == [None, "045", None]


@pytest.mark.parametrize(
    "response,state",
    [
        ({"status": "binded_redirect"}, "binded_redirect"),
        ({"status": "verify_code_blocked"}, "verify_code_blocked"),
        ({"status": "expired"}, "expired"),
        ({**CONFIRM, "bot_token": ""}, "missing_token"),
        ({**CONFIRM, "ilink_user_id": "wrong"}, "identity_error"),
        ({**CONFIRM, "baseurl": "https://not-trusted.invalid"}, "invalid_host"),
        ({"status": "no_such_state"}, "invalid_response"),
    ],
)
def test_terminal_state_persists_no_false_binding(session, response, state):
    with session(response) as (client, calls, _):
        assert not wait_for(client, state)["bound"]
        assert client.post(STATUS, json={}).json() == {"status": state}
        assert not wait_for(client, state)["bound"]
        assert calls == [None]


def test_network_retries_bounded(session):
    with session(*([httpx.ConnectError("private")] * 5)) as (client, calls, _):
        assert not wait_for(client, "network_error")["bound"]
        assert calls == [None] * 5


@pytest.mark.parametrize("action", ["disconnect", "replace", "shutdown"])
def test_pending_login_cancelled_safely(session, action):
    cancelled = []

    async def slow():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
        return CONFIRM

    with session(slow, {"status": "expired"}) as (client, calls, _):
        until = time.monotonic() + 2
        while not calls:
            assert time.monotonic() < until
            time.sleep(0.01)
        if action == "disconnect":
            assert client.post("/api/disconnect", json={}).is_success
            assert not wait_for(client, "idle")["bound"]
        elif action == "replace":
            assert client.post(QR, json={"replace": True}).is_success
            assert not wait_for(client, "expired")["bound"]
    assert cancelled == [True]


def test_expiry_while_call_in_flight(session, monkeypatch):
    deadline = now() + 350

    async def late():
        monkeypatch.setattr(pairing.storage, "now", lambda: deadline)
        return CONFIRM

    with session(late) as (client, _, _):
        assert not wait_for(client, "expired")["bound"]
