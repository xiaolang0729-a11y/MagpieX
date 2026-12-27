"""Offline recovery and endurance tests with synthetic iLink and CLI responses.

Each test uses local subprocesses and a temporary, persistent SQLite directory.
Set MAGPIEX_SOAK=72h to opt into the separate 72-hour wall-clock run.
"""

import json
import os
import time
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from test_cloud_flow import message
from test_production import bind
from test_production import production as production  # noqa: PLC0414 - shared isolated fixture
from timed_replies import timed_reply

from gateway.ilink import ILinkError


def _question(seq):
    return f"请总结样本 {seq}"


def _poll(client, wx, seq):
    assert client.get("/health").json() == {"ok": True, "mode": "live"}
    assert client.get("/api/status").json()["bound"] is True
    # Replay the previous delivery alongside two copies of the new one.
    wx.messages = [message(n, _question(n)) for n in (seq - 1, seq, seq) if n]
    assert client.portal.call(client.app.state.gateway.poll_once)
    assert wx.cursors == ["" if seq == 1 else "secret-cursor"]
    wx.cursors.clear()


def _finish(client, wx, seq, *, already_ran=False):
    gateway = client.app.state.gateway
    if not already_ran:
        assert client.portal.call(gateway.cloud_once, "run")
    assert client.portal.call(gateway.cloud_once, "send")
    assert not client.portal.call(gateway.cloud_once)
    assert len(wx.sent) == 1
    assert timed_reply(wx.sent.pop()) == (f"secret-context-{seq}", "模拟最终答复")
    gateway.store.cleanup()


def _lose_poll(client, wx):
    gateway = client.app.state.gateway
    before = gateway.store.get("cursor")
    with (
        patch.object(gateway.ilink, "poll", side_effect=ILinkError("network_error")),
        pytest.raises(ILinkError),
    ):
        client.portal.call(gateway.poll_once)
    assert gateway.store.get("cursor") == before
    assert client.get("/api/status").json()["bound"] is True
    assert not wx.sent


def test_resume_after_lost_poll_and_restart(production):
    """60 unique questions, six poll failures and six restarts with unfinished work."""
    start, wx, _, home = production
    batch = 10
    rounds = 60
    for completed in range(0, rounds + 1, batch):
        with start() as client:
            gateway = client.app.state.gateway
            if not completed:
                bind(client, home)
            else:
                assert client.get("/api/cloud/login").json()["state"] == "signed_in"
                assert client.get("/api/status").json()["bound"] is True
                # Re-deliver the interrupted batch before draining the durable queue.
                _poll(client, wx, completed)
                _finish(client, wx, completed, already_ran=(completed // batch) % 2 == 0)
            if completed == rounds:
                assert gateway.cloud.status()["counts"] == {"replied": rounds}
                break
            for seq in range(completed + 1, completed + batch + 1):
                if seq == completed + batch // 2:
                    _lose_poll(client, wx)
                _poll(client, wx, seq)
                if seq < completed + batch:
                    _finish(client, wx, seq)
                elif (seq // batch) % 2 == 0:
                    # Alternate restarts before dispatch and after execution, before delivery.
                    assert client.portal.call(gateway.cloud_once, "run")
                assert not wx.sent
    calls = [json.loads(line) for line in (home / "calls").read_text().splitlines()]
    assert calls == [_question(seq) for seq in range(1, rounds + 1)]


@pytest.mark.skipif(os.getenv("MAGPIEX_SOAK") != "72h", reason="explicit 72h wall-clock run only")
def test_72h(production):
    start, wx, _, home = production
    interval = 60
    duration = 72 * 3600
    with start() as client:
        bind(client, home)
        begin = time.monotonic()
        wall = time.time()
        for seq in range(1, duration // interval + 2):
            due = (seq - 1) * interval
            time.sleep(max(0, begin + due - time.monotonic()))
            assert abs(time.time() - wall - due) < 15, "suspend, clock jump or missed sample"
            assert abs(time.monotonic() - begin - due) < 15, "missed sample"
            _poll(client, wx, seq)
            _finish(client, wx, seq)
            print(datetime.now(UTC).isoformat(), "synthetic round trips", seq, flush=True)
        assert time.monotonic() - begin >= duration
        assert len((home / "calls").read_text().splitlines()) == duration // interval + 1


def test_three_days_of_minute_traffic_and_retention(monkeypatch):
    """Accelerated queue clock, no wall-clock waits or external I/O."""
    from types import SimpleNamespace

    from cryptography.fernet import Fernet

    from gateway import store as storage
    from gateway.cloud_queue import CloudQueue

    stamp = int(time.time())
    monkeypatch.setattr(storage, "now", lambda: stamp)
    db = storage.Store(":memory:", Fernet.generate_key())
    owner = {"user_id": "test@im.wechat", "bot_id": "test@im.bot"}
    db.bind(owner)
    queue = CloudQueue(db, SimpleNamespace(thread_id="offline"), "auto", production=True, natural=True)
    queue.enable_direct()
    minute = 60
    try:
        for index in range(72 * 60 + 1):
            if index:
                stamp += minute
            query = _question(index)
            msg = {"id": str(index), "text": query, "sender": owner["user_id"], "context": "synthetic"}
            (mid,) = db.receive(owner, str(index), [msg, msg], ("codex",), queue)
            row, data = queue.claim(lane="run")
            assert row["id"] == mid and data["text"] == query
            queue.result(row, data, answer="已处理")
            sent, out = queue.claim(lane="send")
            assert sent["id"] == mid and out["answer"].startswith("已处理")
            queue.sent(mid, True)
            db.cleanup()
            if index % 60 == 0:
                assert db.get("account") == owner and db.get("cursor") == str(index)
                assert queue.status()["counts"] == {"replied": min(index + 1, storage.TTL // minute)}
                assert not db.db.execute("SELECT id FROM cloud_jobs WHERE data IS NOT NULL").fetchone()
        stamp += storage.TTL
        db.cleanup()
        assert not queue.status()["counts"] and db.get("account") == owner
    finally:
        db.db.close()
