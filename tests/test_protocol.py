"""Exercise the real gateway and encrypted queue. Both network peers are mocked."""

import asyncio
import base64
import json
from unittest.mock import AsyncMock

import pytest
from cryptography.fernet import Fernet

import gateway.store as storage
from gateway.delivery import Delivery, DeliveryError
from gateway.ilink import ILink, SessionExpired
from gateway.protocol import EVENT, Gateway, RPCError
from gateway.store import Store

URL = "https://events.example.test/callback/one"
SECRET = "whsec_" + base64.b64encode(b"test" * 8).decode()
OWNER = "owner@im.wechat"
ACCOUNT = {"user_id": OWNER, "token": "development-secret"}
ROUTES = ("codex", "editor")
MSG = {"id": "42", "sender": OWNER, "text": "/codex 测试原会话", "context": "mock-context"}


def subscribe_params(agent="codex", url=URL, secret=SECRET):
    return {
        "name": EVENT,
        "arguments": {"agent": agent},
        "delivery": {"mode": "webhook", "url": url, "secret": secret},
    }


@pytest.fixture()
def gw(tmp_path):
    store = Store(tmp_path / "store.db", Fernet.generate_key())
    store.bind(ACCOUNT)
    callback = Delivery(("events.example.test",))
    callback.verify = AsyncMock()
    callback.send = AsyncMock()
    link = AsyncMock(spec=ILink)
    link.poll.return_value = "cursor-1", [MSG]
    yield Gateway(store, ROUTES, callback, link)
    store.db.close()


def run(awaitable):
    return asyncio.run(awaitable)


def sub(gw, **kw):
    return run(gw.dispatch("events/subscribe", subscribe_params(**kw)))


def call(gw, tool, args, *, error=False):
    r = run(gw.dispatch("tools/call", {"name": tool, "arguments": args}))
    assert r["isError"] == error
    return json.loads(r["content"][0]["text"])


def ticket(gw):
    event = gw.delivery.send.await_args.args[3]
    assert event["name"] == EVENT
    assert set(event["data"]) == {"message_id", "ticket", "agent"}
    assert event["eventId"] == event["data"]["message_id"]
    return {k: event["data"][k] for k in ("message_id", "ticket")}


def accept(gw):
    sub(gw)
    assert run(gw.poll_once())
    assert run(gw.deliver_once())
    return ticket(gw)


def test_discovery_status_and_subscriptions(gw):
    init = run(gw.dispatch("initialize", {"protocolVersion": "2025-06-18"}))
    assert init["serverInfo"]["name"] == "magpiex"
    assert init["serverInfo"]["title"] == "MagpieX"
    assert init["capabilities"] == {"tools": {}, "events": {}}
    events = run(gw.dispatch("events/list", {}))["events"]
    assert len(events) == 1 and events[0]["name"] == EVENT
    assert events[0]["inputSchema"]["properties"]["agent"]["enum"] == list(ROUTES)
    with pytest.raises(RPCError):
        sub(gw, agent="anonymous")
    with pytest.raises(RPCError):
        sub(gw, url="https://invalid.test/callback")
    gw.delivery.verify.assert_not_awaited()
    first = sub(gw)
    assert first == {**first, "cursor": None, "truncated": False}
    gw.delivery.verify.assert_awaited_once_with(URL, SECRET, first["id"])
    assert sub(gw)["id"] == first["id"]
    with pytest.raises(RPCError):
        sub(gw, url=URL + "/other")
    second = sub(gw, agent="editor", url=URL + "/other")
    assert first["id"] != second["id"]
    run(gw.dispatch("events/unsubscribe", subscribe_params(url=URL + "/other")))
    status = call(gw, "wechat_status", {})
    assert set(status["subscriptions"]) == set(ROUTES)
    assert not any(value in json.dumps(status) for value in (URL, SECRET, OWNER, ACCOUNT["token"]))


def test_challenge_fail_closed_and_secret_rotation(gw):
    gw.delivery.verify.side_effect = DeliveryError("challenge_failed")
    with pytest.raises(RPCError) as failure:
        sub(gw)
    assert failure.value.error == {
        "code": -32015,
        "message": "CallbackEndpointError",
        "data": {"reason": "challenge_failed"},
    }
    assert not gw.status()["subscriptions"]
    gw.delivery.verify.side_effect = None
    sid = sub(gw)["id"]
    new = "whsec_" + base64.b64encode(b"next" * 8).decode()
    gw.delivery.verify.side_effect = DeliveryError("timeout")
    with pytest.raises(RPCError):
        sub(gw, secret=new)
    assert gw.store.open(gw.store.active("codex")["cfg"])["secret"] == SECRET
    gw.delivery.verify.side_effect = None
    assert sub(gw, secret=new)["id"] == sid
    run(gw.poll_once())
    run(gw.deliver_once())
    assert gw.delivery.send.await_args.args[:3] == (URL, new, sid)
    assert gw.delivery.send.await_args.kwargs["previous_secret"] == SECRET


def test_private_commands_only_duplicate_inbox_and_delivery(gw):
    sub(gw)
    ignored = [
        {"sender": "stranger"},
        {"context": ""},
        {"text": "/editor no subscription"},
        {"text": "没有指令前缀"},
        {"text": "/codex"},
        {"text": "/codex " + "x" * 4001},
    ]
    batch = [{**MSG, "id": str(i), **extra} for i, extra in enumerate(ignored)]
    gw.ilink.poll.return_value = "next", batch + [MSG, MSG]
    assert run(gw.poll_once()) and run(gw.poll_once())
    assert gw.ilink.poll.await_args.args == (ACCOUNT, "next")
    assert gw.status()["counts"] == {"queued": 1}
    assert run(gw.deliver_once()) and not run(gw.deliver_once())
    assert gw.delivery.send.await_count == 1
    t = ticket(gw)
    call(gw, "wechat_get_message", {**t, "ticket": "invalid"}, error=True)
    message = call(gw, "wechat_get_message", t)
    assert message["text"] == "测试原会话" and message["agent"] == "codex"
    assert "context" not in message and "ticket" not in message
    args = {**t, "text": "收到"}
    with pytest.raises(RPCError):
        call(gw, "wechat_reply", {**args, "sender": "someone-else"})
    assert call(gw, "wechat_reply", args)["accepted"]
    assert call(gw, "wechat_reply", args)["duplicate"]
    call(gw, "wechat_reply", {**args, "text": "重复发送"}, error=True)
    assert gw.ilink.send.await_args.args[:4] == (ACCOUNT, OWNER, MSG["context"], "收到")
    assert gw.ilink.send.await_count == 1
    assert gw.status()["counts"] == {"replied": 1}


def test_event_retry_reuses_receipt_and_expired_callback_removes_route(gw, monkeypatch):
    ts = storage.now()
    monkeypatch.setattr(storage, "now", lambda: ts)
    sub(gw)
    run(gw.poll_once())
    gw.delivery.send.side_effect = DeliveryError("timeout", retryable=True)
    run(gw.deliver_once())
    t = ticket(gw)
    assert gw.status()["counts"] == {"queued": 1}
    assert not run(gw.deliver_once())
    ts += 4
    gw.delivery.send.side_effect = DeliveryError("http_error", status=410)
    assert run(gw.deliver_once()) and ticket(gw) == t
    assert not gw.status()["subscriptions"] and not gw.status()["counts"]
    call(gw, "wechat_get_message", t, error=True)


def test_unsubscribe_and_expiration_invalidate_ticket(gw, monkeypatch):
    t = accept(gw)
    for _ in range(2):
        assert run(gw.dispatch("events/unsubscribe", subscribe_params())) == {}
    sub(gw, url=URL + "/new")
    call(gw, "wechat_get_message", t, error=True)
    call(gw, "wechat_reply", {**t, "text": "late"}, error=True)
    gw.ilink.poll.return_value = "cursor-2", [{**MSG, "id": "43"}]
    run(gw.poll_once())
    run(gw.deliver_once())
    t2 = ticket(gw)
    assert t != t2
    ts = storage.now() + storage.LEASE + 1
    monkeypatch.setattr(storage, "now", lambda: ts)
    call(gw, "wechat_get_message", t2, error=True)
    gw.store.cleanup()
    assert not gw.status()["subscriptions"] and not gw.status()["counts"]
    gw.ilink.send.assert_not_awaited()


def test_disconnect_erases_inbox_and_discards_pending_poll(gw):
    t = accept(gw)

    async def disconnect_during_poll(*_):
        gw.generation += 1
        gw.store.forget()
        return "old-cursor", [MSG]

    gw.ilink.poll.side_effect = disconnect_during_poll
    assert not run(gw.poll_once()) and not run(gw.poll_once())
    assert not gw.status()["bound"] and not gw.status()["subscriptions"]
    assert gw.store.get("cursor") is None
    gw.store.bind({"user_id": "another-owner"})
    call(gw, "wechat_get_message", t, error=True)
    call(gw, "wechat_reply", {**t, "text": "late"}, error=True)
    gw.ilink.send.assert_not_awaited()


def test_uncertain_reply_never_retried(gw):
    args = {**accept(gw), "text": "回复"}
    gw.ilink.send.side_effect = SessionExpired()
    call(gw, "wechat_reply", args, error=True)
    call(gw, "wechat_reply", args, error=True)
    gw.ilink.send.assert_awaited_once()
    assert gw.status()["counts"] == {"unknown": 1}
    assert gw.poll_state == "expired" and not run(gw.poll_once())


def test_restart_restores_encrypted_queue_without_double_send(tmp_path, gw):
    path = tmp_path / "restart.db"
    key = Fernet.generate_key()

    def restart():
        return Gateway(Store(path, key), ROUTES, gw.delivery, gw.ilink)

    before = restart()
    before.store.bind(ACCOUNT)
    sid = sub(before)["id"]
    run(before.poll_once())
    before.store.db.close()
    data = path.read_bytes()
    for raw in (SECRET, URL, OWNER, MSG["context"], MSG["text"].split()[1], ACCOUNT["token"]):
        assert raw.encode() not in data

    after = restart()
    assert after.store.get("cursor") == "cursor-1"
    assert after.store.active("codex")["id"] == sid
    assert run(after.deliver_once())
    t = ticket(after)
    after.store.reserve_reply(t["message_id"], t["ticket"], "will time out")
    after.store.db.close()

    final = restart()
    try:
        assert final.status()["counts"] == {"unknown": 1}
        call(final, "wechat_reply", {**t, "text": "will time out"}, error=True)
        gw.ilink.send.assert_not_awaited()
    finally:
        final.store.db.close()


def test_skip_backlog_before_subscription_even_on_refresh(gw):
    sub(gw)
    first = gw.store.open(gw.store.active("codex")["cfg"])["start_ms"]
    sub(gw)
    gw.ilink.poll.return_value = "cursor-2", [{**MSG, "sent_ms": first - 1}]
    run(gw.poll_once())
    assert not run(gw.deliver_once())
    assert gw.store.get("cursor") == "cursor-2"
    gw.ilink.poll.return_value = "cursor-3", [{**MSG, "id": "43", "sent_ms": first + 1}]
    run(gw.poll_once())
    assert run(gw.deliver_once())


def test_old_pending_subscription_is_rescreened_before_callback(gw):
    sub(gw)
    assert run(gw.poll_once())
    row = gw.store.pending()
    data = gw.store.open(row["data"])
    data["text"] = "device_code=example"
    with gw.store.db:
        gw.store.db.execute("UPDATE jobs SET data=? WHERE id=?", (gw.store.seal(data), row["id"]))
    assert run(gw.deliver_once())
    gw.delivery.send.assert_not_awaited()
    assert gw.store.pending() is None
    assert not run(gw.deliver_once())
