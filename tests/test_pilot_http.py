"""One owner, one designated test, one reply. External hosts are always simulated."""

import asyncio
import secrets
import sys
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_cloud_flow import FakeWeixin, message, pair

from gateway.app import create_app
from gateway.ilink import SessionExpired
from gateway.store import digest, now
from tools.pilot_client import run

API = "/api/pilot/"
TEST = "/codex 只回复 7264"


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("MAGPIEX_PILOT_ORIGIN", "https://pilot.example.org")
    token = secrets.token_hex(32)
    admin = secrets.token_urlsafe(32)
    settings = {
        "GATEWAY_MODE": "live",
        "STATE_DIR": str(tmp_path / "state"),
        "ADMIN_KEY": admin,
        "DATA_KEY": Fernet.generate_key().decode(),
        "PILOT_TOKEN_SHA256": digest(token),
        "PILOT_EXPIRES": str(now() + 300),
        "RENDER_EXTERNAL_URL": "https://pilot.example.org",
    }
    weixin = FakeWeixin()
    app = create_app(settings, transport=httpx.MockTransport(weixin), workers=False)
    with TestClient(app, base_url=settings["RENDER_EXTERNAL_URL"]) as client:
        yield client, weixin, {"Authorization": "Bearer " + admin}, {"Authorization": "Bearer " + token}


def test_token_cannot_bind_administer_or_fetch_unrelated_data(local):
    client, wx, admin, worker = local
    assert client.get("/api/status", headers=worker).status_code == 401
    for endpoint in ["qr", "disconnect", "remove", "qr/status", "cloud/decision"]:
        assert client.post("/api/" + endpoint, headers=worker, json={}).status_code == 401
    assert client.get(API + "status").status_code == 401
    assert client.get(API + "status", headers=admin).status_code == 401
    assert (
        client.get(API + "status", headers={**worker, "Origin": "https://example.org"}).status_code == 403
    )
    assert client.get("/mcp", headers=worker).status_code in (401, 405)
    assert client.post("/mcp", headers=worker, json={}).status_code == 401
    assert client.post(API + "claim", headers=worker, json={"agent": "research"}).status_code == 400
    assert not wx.sent
    data = client.get("/api/status", headers=admin).json()
    assert data["pilot"]["state"] == "waiting" and data["pilot"]["agent"] == "codex"
    assert client.app.state.gateway.event_routes == ("research",)
    assert client.get(API + "status", headers=worker).json()["bound"] is False


@pytest.mark.parametrize("operation", ["reply", "expired", "disconnect"])
def test_route_receives_only_once_and_never_sends_to_others(local, operation):
    client, wx, admin, worker = local
    gw = client.app.state.gateway
    assert client.post("/api/qr", headers=admin, json={}).is_success
    assert client.post("/api/qr/status", headers=admin, json={}).json()["status"] == "confirmed"
    wx.messages = [
        message(1, TEST + " "),
        message(2, TEST + "\n继续"),
        message(3, "/codex 只回复 5831"),
        message(4, TEST, group_id="group"),
        message(5, TEST, from_user_id="another@im.wechat"),
    ]
    assert client.portal.call(gw.poll_once)

    def post(action, **body):
        return client.post(API + action, headers=worker, json=body)

    assert post("claim").json() == {}
    wx.messages.extend([message(6, TEST), message(6, TEST), message(7, TEST)])
    assert client.portal.call(gw.poll_once)
    claim = post("claim").json()
    assert claim["text"] == "只回复 7264" and set(claim) == {"id", "text"}
    assert post("claim").json() == {}
    good = {"id": claim["id"], "text": "7264"}
    for extra in ({"text": "hello"}, {"sender": "fake"}, {"id": "bad"}):
        assert post("reply", **{**good, **extra}).is_client_error
    assert not wx.sent
    if operation == "disconnect":
        assert client.post("/api/disconnect", headers=admin, json={}).is_success
        assert post("reply", **good).status_code == 401
    elif operation == "expired":

        async def unauthenticated(*args):
            raise SessionExpired()

        gw.ilink.send = unauthenticated
        assert post("reply", **good).status_code == 502
        assert post("reply", **good).status_code == 409
        assert gw.pilot.status()["state"] == "unknown"
    else:
        assert post("reply", **good).json() == {"accepted": True}
        assert post("reply", **good).status_code == 409
        assert client.portal.call(gw.poll_once)
        assert post("claim").json() == {}
    assert wx.sent == ([("secret-context-6", "7264")] if operation == "reply" else [])


def test_server_through_worker_and_local_subprocess(local, tmp_path, monkeypatch):
    client, wx, admin, worker = local
    pair(client, admin)
    wx.messages = [message(10, TEST)]
    assert client.portal.call(client.app.state.gateway.poll_once)
    folder = tmp_path / "pilot"
    folder.mkdir(mode=0o700)
    (folder / "token").write_text(worker["Authorization"][7:])
    (folder / "token").chmod(0o600)
    binary = tmp_path / "fake"
    thread = str(uuid4())
    binary.write_text(
        f"#!{sys.executable}\nTHREAD={thread!r}\n"
        + """import sys,json,os
assert sys.argv[-3:]==["resume",THREAD,"-"]
assert json.loads(sys.stdin.read().splitlines()[-1])=={"text":"只回复 7264"}
assert "PILOT_SECRET_TEST" not in os.environ
assert os.environ["https_proxy"]=="http://offline.invalid:3128"
print(json.dumps({"type":"thread.started","thread_id":THREAD}))
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","phase":"final_answer","text":"7264"}}))
print(json.dumps({"type":"turn.completed"}))
"""
    )
    binary.chmod(0o700)
    for key, val in {
        "CODEX_CLOUD_BIN": str(binary),
        "CODEX_CLOUD_HOME": str(tmp_path),
        "CODEX_THREAD_ID": thread,
        "https_proxy": "http://offline.invalid:3128",
        "PILOT_SECRET_TEST": "isolated",
    }.items():
        monkeypatch.setenv(key, val)
    transport = httpx.ASGITransport(app=client.app)
    assert asyncio.run(run(folder, transport=transport)) == "replied"
    assert asyncio.run(run(folder, transport=transport)) == "already_started"
    assert wx.sent == [("secret-context-10", "7264")]
    assert asyncio.run(run(folder, status_only=True, transport=transport))["state"] == "replied"
