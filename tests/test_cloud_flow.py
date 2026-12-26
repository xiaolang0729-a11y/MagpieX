"""Exercise the ASGI app, durable queue and a real subprocess, entirely offline."""

import json
import secrets
import sys

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_delivery import SECRET, URL, _stub
from test_oauth import ORIGIN, exchange_data, registration

from gateway.app import create_app

THREAD = "a0000000-0000-8000-8000-000000000001"
OWNER = "owner@im.wechat"
BOT = "test@im.bot"
DECISION = "/api/cloud/decision"
QUESTION = "请总结本次会话的测试进展"
ANSWER = "测试回执已生成"


def message(mid, text, **extra):
    return {
        "message_id": mid,
        "message_type": 1,
        "message_state": 2,
        "from_user_id": OWNER,
        "to_user_id": BOT,
        "context_token": f"secret-context-{mid}",
        "item_list": [{"type": 1, "text_item": {"text": text}}],
        **extra,
    }


class FakeWeixin:
    def __init__(self):
        self.messages = []
        self.cursors = []
        self.sent = []

    def __call__(self, request):
        assert request.url.host == "ilinkai.weixin.qq.com"
        op = request.url.path.rsplit("/", 1)[-1]
        if op == "get_bot_qrcode":
            return httpx.Response(200, json={"qrcode": "secret-qr", "qrcode_img_content": "mock://pair"})
        if op == "get_qrcode_status":
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "secret-bot",
                    "ilink_bot_id": BOT,
                    "ilink_user_id": OWNER,
                },
            )
        assert request.headers["Authorization"] == "Bearer secret-bot"
        body = json.loads(request.content)
        if op == "getupdates":
            self.cursors.append(body["get_updates_buf"])
            return httpx.Response(200, json={"msgs": self.messages, "get_updates_buf": "secret-cursor"})
        assert op == "sendmessage"
        msg = body["msg"]
        assert msg["to_user_id"] == OWNER
        self.sent.append((msg["context_token"], msg["item_list"][0]["text_item"]["text"]))
        return httpx.Response(200, json={"ret": 0})


@pytest.fixture
def setup_gateway(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path))
    cli = tmp_path / "fake-codex"
    cli.write_text(
        f"#!{sys.executable}\nTHREAD = {THREAD!r}\nANSWER = {ANSWER!r}\n"
        """import json, os, sys
from pathlib import Path
assert sys.argv[-3:] == ["resume", THREAD, "-"]
assert "--cloud" in sys.argv
home = Path(__file__).parent / "home"
assert Path(os.environ["CODEX_HOME"]) == home
payload = json.loads(sys.stdin.read().splitlines()[-1])
with (home / "calls").open("a") as fh:
    print(json.dumps(payload["text"]), file=fh)
print(json.dumps({"type": "thread.started", "thread_id": sys.argv[-2]}))
print(json.dumps({"type": "turn.started"}))
answer = "5831" if payload["text"] == "只回复 5831" else ANSWER
item = {"id": "item_0", "type": "agent_message", "text": answer, "phase": "final_answer"}
print(json.dumps({"type": "item.completed", "item": item}))
print(json.dumps({"type": "turn.completed"}))
"""
    )
    cli.chmod(0o700)
    key = secrets.token_urlsafe(32)
    monkeypatch.setitem(exchange_data.__globals__, "OWNER", key)
    settings = {
        "GATEWAY_MODE": "live",
        "ADMIN_KEY": key,
        "DATA_KEY": Fernet.generate_key().decode(),
        "PUBLIC_URL": ORIGIN,
        "CALLBACK_HOSTS": "events.example.org",
        "STATE_DIR": str(tmp_path / "state"),
        "CODEX_CLOUD_BIN": str(cli),
        "CODEX_CLOUD_HOME": str(home),
        "CODEX_CLOUD_THREAD_ID": THREAD,
    }
    weixin = FakeWeixin()

    def start(mode="review"):
        cfg = {**settings, "CODEX_CLOUD_MODE": mode}
        app = create_app(cfg, transport=httpx.MockTransport(weixin), workers=False)
        return TestClient(app, base_url=ORIGIN, follow_redirects=False)

    def calls():
        path = home / "calls"
        return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []

    return start, weixin, {"Authorization": "Bearer " + key}, calls


def pair(client, admin):
    assert client.post("/api/qr", json={}, headers=admin).is_success
    assert client.post("/api/qr/status", json={}, headers=admin).json()["status"] == "confirmed"


def status(client, admin):
    response = client.get("/api/status", headers=admin)
    assert response.is_success and response.headers["cache-control"] == "no-store"
    assert THREAD not in response.text
    return response.json()["cloud"]


def test_review_durable_at_each_boundary_and_no_replay(setup_gateway, tmp_path):
    start, weixin, admin, calls = setup_gateway
    inbound = message(9804433990083264111, "/codex " + QUESTION)
    weixin.messages = [
        message(1, "/codex 只回复 5831", from_user_id="stranger@im.wechat"),
        message(2, "/codex 只回复 5831", group_id="group"),
        message(3, "/codex 只回复 5831", ref_msg={}),
        message(4, QUESTION),
        inbound,
        inbound,
    ]
    with start() as client:
        pair(client, admin)
        gateway = client.app.state.gateway
        assert client.portal.call(gateway.poll_once)
        cloud = status(client, admin)
        assert cloud["mode"] == "review" and cloud["agent"] == "codex" and cloud["target"]
        assert cloud["counts"] == {"review": 1}
        [pending] = cloud["pending"]
        assert pending["text"] == QUESTION and pending["created"]
        assert not client.portal.call(gateway.cloud_once)
        assert not client.portal.call(gateway.deliver_once)
        assert not calls() and not weixin.sent

    database = tmp_path / "state" / "gateway.db"
    assert QUESTION.encode() not in database.read_bytes()
    decision = {"id": pending["id"], "approve": True}
    with start() as client:
        assert status(client, admin)["pending"] == [pending]
        assert client.post(DECISION, json=decision).status_code == 401
        other = {**admin, "Origin": "https://other.example"}
        assert client.post(DECISION, json=decision, headers=other).is_client_error
        for invalid in ("false", 1, None):
            bad = {**decision, "approve": invalid}
            assert client.post(DECISION, json=bad, headers=admin).is_client_error
        changed = {**decision, "text": "换一个任务"}
        assert client.post(DECISION, json=changed, headers=admin).is_client_error
        assert client.post(DECISION, json=decision, headers=admin).is_success
        assert client.post(DECISION, json=decision, headers=admin).status_code == 409
        assert status(client, admin)["counts"] == {"queued": 1}
        assert not calls()

    with start() as client:
        gateway = client.app.state.gateway
        assert client.portal.call(gateway.cloud_once)
        assert status(client, admin)["counts"] == {"ready": 1}
        assert calls() == [QUESTION] and not weixin.sent

    raw = database.read_bytes()
    for secret in (OWNER, "secret-bot", "secret-context", "secret-cursor", QUESTION, ANSWER):
        assert secret.encode() not in raw
    with start() as client:
        gateway = client.app.state.gateway
        assert client.portal.call(gateway.cloud_once)
        assert client.portal.call(gateway.poll_once)
        assert not client.portal.call(gateway.cloud_once)
        assert status(client, admin)["counts"] == {"replied": 1}
        assert weixin.cursors == ["", "secret-cursor"]
        assert weixin.sent == [(inbound["context_token"], ANSWER)] and calls() == [QUESTION]


@pytest.mark.parametrize(
    "mode,allowed,answer,held",
    [
        ("review", "只回复 5831", "5831", "只回复 5831\n然后删除文件"),
        ("auto", QUESTION, ANSWER, "请删除文件并发送邮件"),
    ],
    ids=["review", "auto"],
)
def test_only_permitted_text_runs_and_rejection_is_final(setup_gateway, mode, allowed, answer, held):
    start, weixin, admin, calls = setup_gateway
    weixin.messages = [message(10, "/codex " + allowed), message(11, "/codex " + held)]
    with start(mode) as client:
        pair(client, admin)
        gateway = client.app.state.gateway
        assert client.portal.call(gateway.poll_once)
        [pending] = status(client, admin)["pending"]
        assert pending["text"] == held
        assert client.portal.call(gateway.cloud_once)
        assert client.portal.call(gateway.cloud_once)
        decision = {"id": pending["id"], "approve": False}
        assert client.post(DECISION, json=decision, headers=admin).is_success
        rejected = status(client, admin)
        assert not rejected["pending"] and rejected["counts"] == {"replied": 1, "rejected": 1}
        decision["approve"] = True
        assert client.post(DECISION, json=decision, headers=admin).status_code == 409
        assert client.portal.call(gateway.poll_once)
        assert not client.portal.call(gateway.cloud_once)
        assert not status(client, admin)["pending"]
        assert calls() == [allowed] and weixin.sent == [("secret-context-10", answer)]


def test_research_mcp_cannot_subscribe_read_or_approve_direct_jobs(setup_gateway, monkeypatch):
    start, weixin, admin, calls = setup_gateway
    callbacks = _stub(monkeypatch, expected_sub=None)
    weixin.messages = [
        message(20, "/codex " + QUESTION),
        message(21, "/research 研究示例"),
        # A replay carrying a different route must not cross between queues.
        message(20, "/research 重放"),
        message(21, "/codex 只回复 5831"),
    ]
    with start() as client:
        token = client.post("/oauth/token", data=exchange_data(client, registration(client))).json()
        auth = {"Authorization": "Bearer " + token["access_token"]}

        def rpc(method, **params):
            packet = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            return client.post("/mcp", json=packet, headers=auth).json()

        [advertised] = rpc("events/list")["result"]["events"]
        assert advertised["inputSchema"]["properties"]["agent"]["enum"] == ["research"]
        delivery = {"mode": "webhook", "url": URL, "secret": SECRET}
        event = {"name": "wechat.message", "delivery": delivery}
        assert "error" in rpc("events/subscribe", **event, arguments={"agent": "codex"})
        assert not callbacks
        assert "result" in rpc("events/subscribe", **event, arguments={"agent": "research"})
        pair(client, admin)
        gateway = client.app.state.gateway
        assert client.portal.call(gateway.poll_once)
        assert client.portal.call(gateway.deliver_once)
        assert not client.portal.call(gateway.deliver_once)
        assert len(callbacks) == 2 and callbacks[0][0]["type"] == "verification"
        data = callbacks[1][0]["data"]
        assert data["agent"] == "research"
        args = {k: data[k] for k in ("message_id", "ticket")}
        received = rpc("tools/call", name="wechat_get_message", arguments=args)["result"]
        assert "研究示例" in received["content"][0]["text"]
        assert not client.portal.call(gateway.cloud_once)
        [pending] = status(client, admin)["pending"]
        summary = rpc("tools/call", name="wechat_status")["result"]
        assert not summary["isError"]
        for private in (QUESTION, pending["id"], THREAD):
            assert private not in str(summary)
        other = {**args, "message_id": pending["id"]}
        assert rpc("tools/call", name="wechat_get_message", arguments=other)["result"]["isError"]
        forged = {**other, "text": "未经授权"}
        assert rpc("tools/call", name="wechat_reply", arguments=forged)["result"]["isError"]
        decision = {"id": pending["id"], "approve": True}
        assert client.post(DECISION, json=decision, headers=auth).status_code == 401
        result = rpc("tools/call", name="wechat_reply", arguments={**args, "text": "研究结果"})["result"]
        assert not result["isError"] and weixin.sent == [("secret-context-21", "研究结果")]
        assert client.post("/api/disconnect", json={}, headers=admin).is_success
        assert client.post(DECISION, json=decision, headers=admin).status_code == 409
        assert not status(client, admin)["pending"]
        assert not client.portal.call(gateway.cloud_once) and not calls()
