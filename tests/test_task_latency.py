"""Offline timing, privacy, routing and scheduling checks for the paired gateway."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired_fixture
from test_direct_tasks import production as production_fixture
from test_media_flow import incoming
from test_weixin_media import IMAGE

from gateway import cloud_queue, feedback, protocol, store
from gateway.cloud_cli import CloudError
from gateway.ilink import ILinkError

paired = paired_fixture
production = production_fixture


@pytest.mark.parametrize("busy", [False, True])
def test_latency_is_for_the_accepted_result_and_survives_an_overlapping_turn(paired, monkeypatch, busy):
    c, gw, wx = paired
    gw.enable_feedback()
    start = time.time_ns() // 1_000_000 + 1000
    now = [start]
    monkeypatch.setattr(cloud_queue, "_now_ms", lambda: now[0])
    monkeypatch.setattr(feedback, "_wall_ms", lambda: now[0])
    monkeypatch.setattr(feedback, "_tick_ms", lambda: now[0] - start)
    monkeypatch.setattr(store, "now", lambda: now[0] // 1000)
    wx.messages = [
        incoming(1, IMAGE),
        message(2, "private-fixture", create_time_ms=start - 137),
        message(3, "第二个问题", create_time_ms=start + 1),
    ]

    async def prepare(*a, **kw):
        now[0] += 103
        return [{"format": "image", "content": "text"}], [b"image"]

    async def answer(text, *, on_stage, **kwargs):
        now[0] += 200
        if text == "private-fixture":
            if busy and gw.cloud.runner.run.await_count == 1:
                raise CloudError("busy")
            on_stage("started")
        now[0] += 300
        on_stage("responding")
        return "answer"

    monkeypatch.setattr(protocol, "prepare", prepare)
    gw.cloud.runner.run = AsyncMock(side_effect=answer)
    assert c.portal.call(gw.poll_once)
    now[0] += 105
    assert c.portal.call(gw.cloud_once, "run")
    if busy:
        now[0] += 1000
        assert c.portal.call(gw.cloud_once, "run")
    now[0] += 10
    assert c.portal.call(gw.cloud_once, "run")
    now[0] += 30

    def latency():
        return c.get("/api/status").json()["cloud"]["latency"]

    assert latency() is None
    assert c.portal.call(gw.cloud_once, "send")
    assert latency() == {
        "ingress_ms": 137,
        "queue_ms": 105 + (1303 if busy else 0),
        "prepare_ms": 0 if busy else 103,
        "connect_ms": 200,
        "process_ms": 300,
        "send_ms": 540,
        "total_ms": 1248 + (1200 if busy else 0),
    }
    assert c.portal.call(gw.cloud_once, "send")
    last = latency()
    assert last["ingress_ms"] is None and last["connect_ms"] is None
    assert last["send_ms"] == 30 and last["process_ms"] == 500
    assert "private-fixture" not in str(last)
    assert not gw.store.db.execute("SELECT 1 FROM cloud_jobs WHERE data IS NOT NULL").fetchone()
    wx.messages = [message(4, "进度"), message(5, "无法投递")]
    assert c.portal.call(gw.poll_once)
    assert c.portal.call(gw.cloud_once, "send")
    assert latency() == last
    gw.ilink.send = AsyncMock(side_effect=ILinkError("fixture"))
    assert c.portal.call(gw.cloud_once, "run")
    assert c.portal.call(gw.cloud_once, "send")
    assert latency() == last
    gw.revoke_media()
    assert latency() is None


def test_direct_busy_delays_are_bounded_and_unknown_does_not_retry(paired, monkeypatch):
    c, gw, wx = paired
    clock = [store.now()]
    monkeypatch.setattr(store, "now", lambda: clock[0])
    wx.messages = [message(1, "继续"), message(2, "第二项")]
    assert c.portal.call(gw.poll_once)
    gw.cloud.runner.run.side_effect = CloudError("busy")
    for expected in (1, 2, 3, 4, 4, 4, 4, 8, 8):
        assert c.portal.call(gw.cloud_once, "run")
        assert gw.cloud.runner.run.await_args.args == ("继续",)
        clock[0] += expected - 1
        assert not c.portal.call(gw.cloud_once, "run")
        clock[0] += 1
    gw.cloud.runner.run.side_effect = CloudError()
    assert c.portal.call(gw.cloud_once, "run")
    assert c.portal.call(gw.cloud_once, "run")
    assert gw.cloud.runner.run.await_args.args == ("第二项",)
    assert not c.portal.call(gw.cloud_once, "run")
    assert gw.cloud.status()["counts"] == {"unknown": 2}


def test_no_cursor_rewrite_on_empty_same_cursor_poll(paired):
    c, gw, _ = paired
    gw.ilink.poll = AsyncMock(return_value=("cursor", []))
    assert c.portal.call(gw.poll_once)
    assert gw.store.get("cursor") == "cursor"
    changes = gw.store.db.total_changes
    assert c.portal.call(gw.poll_once)
    assert gw.store.db.total_changes == changes and not gw._poll_accepted
    gw.ilink.poll.return_value = ("next", [])
    assert c.portal.call(gw.poll_once)
    assert gw.store.get("cursor") == "next"


def test_poll_bursts_only_for_new_messages_with_a_hard_cap(paired, monkeypatch):
    from types import SimpleNamespace

    _, gw, _ = paired
    waits = []

    class Finished(Exception):
        pass

    async def sleep(delay):
        waits.append(delay)
        if len(waits) == 7:
            raise Finished

    async def scenario():
        # Patch only the gateway's sleep, not other tasks or the event-loop clock.
        async def poll():
            gw._poll_accepted = len(waits) not in (4, 6)
            return True

        monkeypatch.setattr(gw, "poll_once", poll)
        monkeypatch.setattr(protocol, "asyncio", SimpleNamespace(sleep=sleep))
        with pytest.raises(Finished):
            await gw.poll_loop()

    asyncio.run(scenario())
    assert waits[:3] == [0, 0, 0] and waits[5] == 0
    assert all(0 < waits[index] <= 0.3 for index in (3, 4, 6))


def test_last_duration_stays_local_and_does_not_consume_an_attachment(paired):
    c, gw, wx = paired
    gw.enable_feedback()
    wx.messages = [message(1, "耗时明细")]
    assert c.portal.call(gw.poll_once) and c.portal.call(gw.cloud_once)
    assert "暂无" in wx.sent[-1][1]
    wx.messages = [message(2, "介绍项目")]
    assert c.portal.call(gw.poll_once) and c.portal.call(gw.cloud_once) and c.portal.call(gw.cloud_once)
    wx.messages = [incoming(3, IMAGE), message(4, "耗时明细")]
    assert c.portal.call(gw.poll_once) and c.portal.call(gw.cloud_once) and c.portal.call(gw.cloud_once)
    text = wx.sent[-1][1]
    assert "连接与处理" in text and "发送回复" in text and "介绍项目" not in text
    assert "本次任务耗时" not in text and gw.cloud.status()["media"]["count"] == 1
    gw.cloud.runner.run.assert_awaited_once()
    assert "latency" not in c.get("/health").text


@pytest.mark.parametrize("queued_together", [False, True])
def test_overlap_is_only_for_the_approved_next_job_and_the_cli_stays_serial(paired, queued_together):
    from test_media_flow import picture

    c, gw, wx = paired
    gw.enable_feedback()

    async def scenario():
        entered, release, fetched = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def run(text, *, on_stage, **kwargs):
            on_stage("started")
            if text == "第一项":
                entered.set()
                await release.wait()
            else:
                assert text == "修图" and len(kwargs["images"]) == 1
            return "answer"

        async def download(*a, **kw):
            fetched.set()
            return picture()

        gw.ilink.download_media = AsyncMock(side_effect=download)
        gw.cloud.runner.run = AsyncMock(side_effect=run)
        photo, caption = incoming(2, IMAGE), message(3, "修图")
        wx.messages = [message(1, "第一项")] + ([photo, caption] if queued_together else [])
        assert await gw.poll_once()
        first = asyncio.create_task(gw.cloud_once("run"))
        async with asyncio.timeout(3):
            await entered.wait()
            if not queued_together:
                wx.messages = [photo]
                assert await gw.poll_once()
                await asyncio.sleep(0)
                assert not fetched.is_set()
                wx.messages = [caption]
                assert await gw.poll_once()
            await fetched.wait()
            assert not await gw.cloud_once("run")
            gw.cloud.runner.run.assert_awaited_once()
            release.set()
            assert await first
            assert await gw.cloud_once("run")
            gw.ilink.download_media.assert_awaited_once()
            assert gw.cloud.runner.run.await_count == 2
            assert await gw.cloud_once("send") and await gw.cloud_once("send")
            assert [c[0] for c in wx.sent] == ["secret-context-1", "secret-context-3"]

    c.portal.call(scenario)


def test_revoke_during_lookahead_never_releases_private_attachment(paired):
    c, gw, wx = paired
    gw.enable_feedback()

    async def scenario():
        entered, canceled = asyncio.Event(), asyncio.Event()

        async def run(text, *, on_stage, **kw):
            on_stage("started")
            await entered.wait()
            gw.expire_wechat()
            await canceled.wait()
            return "answer"

        async def download(*a, **kw):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                canceled.set()

        gw.ilink.download_media = AsyncMock(side_effect=download)
        gw.cloud.runner.run = AsyncMock(side_effect=run)
        wx.messages = [message(1, "第一项"), incoming(2, IMAGE), message(3, "修图")]
        assert await gw.poll_once()
        async with asyncio.timeout(3):
            assert await gw.cloud_once("run")
            assert not await gw.cloud_once("run")
            assert canceled.is_set() and not wx.sent
            gw.cloud.runner.run.assert_awaited_once()

    c.portal.call(scenario)
