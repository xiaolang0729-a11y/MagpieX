"""Synthetic owner/CLI, real gateway, local processes and persistent SQLite.

Run a short recovery exercise by default. Set MAGPIEX_SOAK=72h only for the
explicit wall-clock endurance run. No real account or network I/O is used.
"""

import os
import time
from datetime import UTC, datetime
from unittest.mock import patch

import pytest
from test_cloud_flow import message
from test_production import bind
from test_production import production as production  # noqa: PLC0414 - share the isolated pytest fixture
from timed_replies import timed_reply

from gateway.ilink import ILinkError


def roundtrip(client, wx, seq):
    gateway = client.app.state.gateway
    cmd = f"请总结样本 {seq}"
    # A duplicated delivery must still have just one answer.
    wx.messages = [message(seq, cmd), message(seq, cmd)]
    assert client.get("/health").json() == {"ok": True, "mode": "live"}
    assert client.portal.call(gateway.poll_once)
    assert client.portal.call(gateway.cloud_once)
    assert client.portal.call(gateway.cloud_once)
    assert not client.portal.call(gateway.cloud_once)
    assert len(wx.sent) == 1
    assert timed_reply(wx.sent.pop()) == (f"secret-context-{seq}", "模拟最终答复")
    assert client.get("/api/status").json()["bound"] is True
    wx.cursors.clear()
    gateway.store.cleanup()


def test_resume_after_lost_poll_and_restart(production):
    start, wx, _, home = production
    with start() as client:
        bind(client, home)
        roundtrip(client, wx, 1)
        gateway = client.app.state.gateway
        before = gateway.store.get("cursor")
        with (
            patch.object(gateway.ilink, "poll", side_effect=ILinkError("network_error")),
            pytest.raises(ILinkError),
        ):
            client.portal.call(gateway.poll_once)
        assert gateway.store.get("cursor") == before
        assert not wx.sent
        roundtrip(client, wx, 2)
    with start() as client:
        assert client.get("/api/cloud/login").json()["state"] == "signed_in"
        roundtrip(client, wx, 3)
        assert len((home / "calls").read_text().splitlines()) == 3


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
            roundtrip(client, wx, seq)
            print(datetime.now(UTC).isoformat(), "synthetic round trips", seq, flush=True)
        assert time.monotonic() - begin >= duration
