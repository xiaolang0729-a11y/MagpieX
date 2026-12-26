"""Whole process contract, with fake iLink and a signed local callback instead of external traffic."""

import asyncio
import json
import secrets

import httpx
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_delivery import SECRET, URL, _stub
from test_oauth import ORIGIN, exchange_data, registration

from gateway.app import create_app


def test_two_routes_without_any_external_traffic(tmp_path):
    with TestClient(create_app({"GATEWAY_MODE": "demo", "STATE_DIR": str(tmp_path)})) as client:
        assert client.get("/health").json() == {"ok": True, "mode": "demo"}
        for path in ("/", "/ui.css", "/ui.js"):
            assert client.get(path).is_success
        for route in ("codex", "research"):
            r = client.post("/api/simulate", json={"text": "/" + route + " 第一条"}).json()
            assert r["accepted"] and r["agent"] == route and "第一条" in r["reply"]
        for other in ("没有命令", "/codex", "/unknown 测试"):
            assert not client.post("/api/simulate", json={"text": other}).json()["accepted"]
        assert client.get("/api/status").json()["counts"] == {}
        for path in (
            "/mcp",
            "/api/qr",
            "/api/qr/status",
            "/api/disconnect",
            "/api/remove",
            "/oauth/register",
        ):
            assert client.post(path, json={}).status_code == 403
    assert not list(tmp_path.iterdir())


def test_real_app_with_mocked_external_services(tmp_path, monkeypatch):
    calls = _stub(monkeypatch, expected_sub=None)
    outbound = []
    msg = {
        "message_id": 9804433990083264111,
        "message_type": 1,
        "message_state": 2,
        "from_user_id": "wxowner@im.wechat",
        "to_user_id": "sample@im.bot",
        "context_token": "secret-context",
        "item_list": [{"type": 1, "text_item": {"text": "/codex 只回复示例编号 9501"}}],
    }

    def weixin(req):
        assert req.url.host == "ilinkai.weixin.qq.com"
        op = req.url.path.split("/")[-1]
        if op == "get_bot_qrcode":
            return httpx.Response(200, json={"qrcode": "secret-qr", "qrcode_img_content": "demo://example"})
        if op == "get_qrcode_status":
            if not req.url.params.get("verify_code"):
                return httpx.Response(200, json={"status": "need_verifycode"})
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "secret-bot",
                    "ilink_bot_id": msg["to_user_id"],
                    "ilink_user_id": msg["from_user_id"],
                },
            )
        assert req.headers["Authorization"] == "Bearer secret-bot"
        if op == "getupdates":
            return httpx.Response(200, json={"msgs": [msg, msg], "get_updates_buf": "private-cursor"})
        assert op == "sendmessage"
        outbound.append(json.loads(req.content)["msg"])
        return httpx.Response(200, json={"ret": 0})

    key = secrets.token_urlsafe(32)
    options = {
        "GATEWAY_MODE": "live",
        "ADMIN_KEY": key,
        "DATA_KEY": Fernet.generate_key().decode(),
        "PUBLIC_URL": ORIGIN,
        "CALLBACK_HOSTS": "events.example.org",
        "STATE_DIR": str(tmp_path),
    }
    mock = httpx.MockTransport(weixin)
    app = create_app(options, transport=mock, workers=False)
    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as client:
        assert client.get("/api/status").status_code == 401
        assert client.post("/mcp", json={}).status_code == 401
        admin = {"Authorization": "Bearer " + key}
        assert client.post("/api/qr", json={}, headers=admin).status_code == 409
        assert (
            client.post(
                "/api/disconnect", json={}, headers={**admin, "Origin": "https://other.example"}
            ).status_code
            == 403
        )
        assert client.post("/mcp", json={}, headers=admin).status_code == 401
        # Use the helpers' test form value, while keeping the application's strong key.
        monkeypatch.setitem(exchange_data.__globals__, "OWNER", key)
        token = client.post("/oauth/token", data=exchange_data(client, registration(client))).json()[
            "access_token"
        ]
        auth = {"Authorization": "Bearer " + token}
        assert client.get("/api/status", headers=auth).status_code == 401

        def rpc(method, params=None):
            packet = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
            resp = client.post("/mcp", json=packet, headers=auth)
            assert resp.status_code == 200
            return resp.json()["result"]

        assert "events" in rpc("initialize", {"protocolVersion": "2025-06-18"})["capabilities"]
        assert [i["name"] for i in rpc("events/list")["events"]] == ["wechat.message"]
        assert len(rpc("tools/list")["tools"]) == 3
        sid = rpc(
            "events/subscribe",
            {
                "name": "wechat.message",
                "arguments": {"agent": "codex"},
                "delivery": {"mode": "webhook", "url": URL, "secret": SECRET},
            },
        )["id"]
        assert calls[0][0]["type"] == "verification"
        image = client.post("/api/qr", json={}, headers=admin).json()["image"]
        assert image.startswith("data:image/svg+xml;base64,")
        assert client.post("/api/qr/status", json={}, headers=admin).json() == {"status": "need_verifycode"}
        assert client.post("/api/qr/status", json={"verify_code": "4365"}, headers=admin).json() == {
            "status": "confirmed"
        }
        assert asyncio.run(app.state.gateway.poll_once())
        assert asyncio.run(app.state.gateway.deliver_once())
        assert not asyncio.run(app.state.gateway.deliver_once())
        event, headers, raw = calls[1]
        assert "9501" not in raw.decode() and headers["X-MCP-Subscription-Id"] == sid
        args = {k: event["data"][k] for k in ("ticket", "message_id")}
        received = rpc("tools/call", {"name": "wechat_get_message", "arguments": args})
        assert "9501" in received["content"][0]["text"]
        for _ in range(2):
            assert not rpc(
                "tools/call", {"name": "wechat_reply", "arguments": {**args, "text": "收到 9501"}}
            )["isError"]
        assert len(outbound) == 1 and outbound[0]["to_user_id"] == msg["from_user_id"]
        assert outbound[0]["context_token"] == msg["context_token"]
        assert outbound[0]["item_list"][0]["text_item"]["text"] == "收到 9501"
        assert client.get("/api/status", headers=admin).json()["counts"] == {"replied": 1}
        raw = (tmp_path / "gateway.db").read_bytes()
        for secret in (
            "secret-context",
            "secret-bot",
            "private-cursor",
            "只回复示例编号",
            args["ticket"],
            URL,
            SECRET,
        ):
            assert secret.encode() not in raw
        assert client.post("/api/disconnect", json={}, headers=admin).is_success
        assert client.post("/mcp", json={}, headers=auth).status_code == 401
        assert not client.get("/api/status", headers=admin).json()["bound"]


def test_render_preflight_and_pair_before_subscription(tmp_path):
    endpoints = []

    def fake(req):
        action = req.url.path.rsplit("/", 1)[1]
        endpoints.append(action)
        if action == "get_bot_qrcode":
            return httpx.Response(200, json={"qrcode": "sensitive", "qrcode_img_content": "mock://login"})
        if action == "get_qrcode_status":
            return httpx.Response(
                200,
                json={
                    "status": "confirmed",
                    "bot_token": "fake",
                    "ilink_bot_id": "bot@im.bot",
                    "ilink_user_id": "owner@im.wechat",
                },
            )
        assert action == "getupdates"
        return httpx.Response(
            200,
            json={
                "msgs": [
                    {
                        "message_id": 5,
                        "message_type": 1,
                        "from_user_id": "owner@im.wechat",
                        "context_token": "private",
                        "item_list": [{"type": 1, "text_item": {"text": "/codex ignore before sub"}}],
                    }
                ],
                "get_updates_buf": "c2",
            },
        )

    key = secrets.token_urlsafe(32)
    cfg = {
        "GATEWAY_MODE": "live",
        "ADMIN_KEY": key,
        "DATA_KEY": Fernet.generate_key().decode(),
        "RENDER_EXTERNAL_URL": ORIGIN,
        "STATE_DIR": str(tmp_path),
    }
    app = create_app(cfg, transport=httpx.MockTransport(fake), workers=False)
    with TestClient(app, base_url=ORIGIN) as c:
        assert c.post("/api/qr/probe", json={}).status_code == 401
        c.headers.update({"Authorization": "Bearer " + key})
        assert c.get("/api/status").json()["mcp_url"] == ORIGIN + "/mcp"
        assert c.post("/api/qr/probe", json={}).json() == {"qr_available": True, "bound": False}
        assert c.post("/api/qr/status", json={}).json() == {"status": "expired"}
        assert endpoints == ["get_bot_qrcode"]
        assert c.post("/api/qr", json={"pair_first": "yes"}).status_code == 409
        assert c.post("/api/qr", json={"pair_first": True}).json()["image"].startswith("data:image/")
        assert c.post("/api/qr/probe", json={}).status_code == 409
        assert c.post("/api/qr/status", json={}).json() == {"status": "confirmed"}
        assert c.post("/api/qr/probe", json={}).status_code == 409
        assert asyncio.run(app.state.gateway.poll_once())
        status = c.get("/api/status").json()
        assert status["bound"] and not status["subscriptions"] and not status["counts"]
        assert not asyncio.run(app.state.gateway.deliver_once())
        assert c.post("/api/disconnect", json={}).is_success
