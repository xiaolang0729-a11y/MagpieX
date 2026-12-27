"""Synthetic iLink acknowledgements and owner-only expiry summaries."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.fernet import Fernet
from test_ilink import ACCOUNT, OWNER, run
from test_image_upload import CONFIG, HEADERS, send
from test_weixin_media import request_handler

from gateway import store
from gateway.cloud_cli import CloudError
from gateway.cloud_queue import CloudQueue
from gateway.ilink import ILink, ILinkError
from gateway.protocol import Gateway


@pytest.mark.parametrize(
    "reply",
    [
        {},
        {"ret": 0},
        {"errcode": "0"},
        {"ret": "0", "errmsg": ""},
        {"ret": 0, "errmsg": "OK"},
        {"message_id": "1234"},
        {"client_id": "test-id", "msg_id": 1234, "success": True},
    ],
)
def test_send_accepts_zero_and_omitted_default_fields(reply):
    async def submit(api):
        await api.send(ACCOUNT, OWNER, "mock-context", "hello", "test-id")

    run(submit, reply)


@pytest.fixture
def gateway():
    db = store.Store(":memory:", Fernet.generate_key())
    db.bind(ACCOUNT)
    runner = SimpleNamespace(thread_id="mock-thread", run=AsyncMock(return_value="测试结果"))
    queue = CloudQueue(db, runner, "auto", natural=True, production=True)
    gw = Gateway(db, ("codex",), None, AsyncMock(spec=ILink), cloud=queue)
    gw.enable_feedback()
    yield gw
    db.db.close()


def ingest(gw, mid, text="这段消息不应出现在进度里"):
    msg = {"id": mid, "sender": OWNER, "context": "mock-context", "text": text}
    return gw.store.receive(ACCOUNT, "cursor", [msg], gw.routes, gw.cloud)


@pytest.mark.parametrize(
    "ack",
    [
        {"success": False, "error": "private"},
        {"ret": 0, "errcode": "12"},
        {"ret": False},
        {"ret": 0.0},
        {"errcode": None},
        {"ret": 0, "errmsg": "private"},
        {"ret": "0", "ok": False},
        {"error": "private"},
        {"status": "failed"},
        {"unrelated": "private"},
        {"message_id": False},
        {"ret": 0, "client_id": "does-not-match"},
        httpx.Response(200, content=b'{"ret":4,"ret":0}'),
    ],
)
def test_unconfirmed_ack_never_counts_as_delivered_or_retries(gateway, ack):
    gw = gateway

    async def scenario(api):
        gw.ilink = api
        [mid] = ingest(gw, "1")
        assert await gw.cloud_once("run")
        assert await gw.cloud_once("send")
        assert not ingest(gw, "1")
        assert not await gw.cloud_once("send")
        assert gw.feedback.latency is None
        row = gw.store.db.execute("SELECT state,error,data FROM cloud_jobs WHERE id=?", (mid,)).fetchone()
        assert tuple(row) == ("unknown", "send", None)
        assert gw.cloud.status()["last_reply"] == 0

    run(scenario, ack)


def test_image_final_ack_with_failure_is_not_retried():
    async def scenario(api):
        with pytest.raises(ILinkError) as caught:
            await send(api)
        assert "private" not in str(caught.value)

    request_handler(scenario, CONFIG, httpx.Response(200, headers=HEADERS), {"ret": 0, "error": "private"})


@pytest.mark.parametrize("expiry", ["not_cleaned", "cleanup", "claim", "ready"])
def test_expiry_visible_in_progress_without_replay_or_message_contents(gateway, monkeypatch, expiry):
    gw = gateway
    clock = store.now()
    monkeypatch.setattr(store, "now", lambda: clock)

    async def scenario():
        nonlocal clock
        [mid] = ingest(gw, "1")
        if expiry != "ready":
            gw.cloud.runner.run.side_effect = CloudError("busy")
        assert await gw.cloud_once("run")
        clock += store.CLOUD_WAIT_LIMIT - 1
        assert "过期" not in gw.feedback.summary()
        clock += 1
        if expiry == "cleanup":
            gw.store.cleanup()
        elif expiry == "claim":
            assert not gw.cloud.claim(lane="run")
        assert not gw.ilink.send.await_count
        ingest(gw, "2", "进度")
        gw.store.cleanup()
        assert await gw.cloud_once("send")
        gw.ilink.send.assert_awaited_once()
        message = gw.ilink.send.await_args.args[3]
        assert "1 条" in message and "已过期" in message and "原 Codex 会话" in message
        assert "无需重发" not in message and "这段消息" not in message
        assert mid not in message and "mock-context" not in message and "#" not in message
        assert not await gw.cloud_once("run")
        gw.cloud.runner.run.assert_awaited_once()
        clock += 30 * 60
        assert "过期" not in gw.feedback.summary()

    asyncio.run(scenario())


def test_progress_counts_expiries_separately_from_new_tasks(gateway, monkeypatch):
    gw = gateway
    clock = store.now()
    monkeypatch.setattr(store, "now", lambda: clock)
    ingest(gw, "1")
    ingest(gw, "2")
    clock += store.CLOUD_WAIT_LIMIT
    ingest(gw, "3")
    summary = gw.feedback.summary()
    assert "2 条任务或待发回复已过期" in summary and "排队 1 个" in summary
    assert "前面还有" not in summary
    gw.store.cleanup()
    assert gw.feedback.summary() == summary
