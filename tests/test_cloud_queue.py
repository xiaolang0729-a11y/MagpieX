"""Offline safety checks for acknowledged, busy and ambiguous delivery states."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from gateway import store as storage
from gateway.app import create_app
from gateway.cloud_cli import CloudError
from gateway.cloud_queue import MAX_REPLY, WAIT_LIMIT, CloudQueue
from gateway.ilink import ILink, ILinkError, SessionExpired
from gateway.protocol import Gateway
from gateway.store import TTL, StateError, Store

OWNER = {"user_id": "test@im.wechat", "bot_id": "mock@im.bot"}
ECHO = "只回复 5831"
QUERY = "请总结项目进度"
ROUTES = ("codex",)
run = asyncio.run


@pytest.fixture
def rig(tmp_path, monkeypatch):
    clock = [2000000000]
    monkeypatch.setattr(storage, "now", lambda: clock[0])
    path, key = tmp_path / "gateway.db", Fernet.generate_key()
    runner = SimpleNamespace(thread_id=str(uuid4()), run=AsyncMock(return_value="5831"))
    link = AsyncMock(spec=ILink)
    connections = []

    def restart(mode="review"):
        if connections:
            connections[-1].db.close()
        store = Store(path, key)
        connections.append(store)
        if not store.get("account"):
            store.bind(OWNER)
        cloud = CloudQueue(store, runner, mode)
        return Gateway(store, ROUTES, None, link, cloud=cloud)

    yield restart, runner, link, clock
    for store in connections:
        store.db.close()


def inbound(mid, text=ECHO, **extra):
    return {
        "sender": OWNER["user_id"],
        "text": "/codex " + text,
        "context": f"ctx-{mid}",
        "id": mid,
        **extra,
    }


def ingest(gw, *messages):
    return gw.store.receive(OWNER, "cursor", list(messages), ROUTES, gw.cloud)


def assert_scrubbed(gw):
    assert not gw.store.db.execute("SELECT 1 FROM cloud_jobs WHERE data IS NOT NULL").fetchone()


def test_busy_remains_first_across_restart_and_no_duplicate(rig):
    restart, runner, link, clock = rig
    gw = restart()
    runner.run.side_effect = [CloudError("busy"), "5831", "42"]
    assert len(ingest(gw, inbound(1), inbound(2, "请只回复数字 42"), inbound(1))) == 2
    assert run(gw.cloud_once())
    assert gw.cloud.status()["last_error"] == "busy"
    gw = restart()
    assert not run(gw.cloud_once())
    assert not ingest(gw, inbound(1))
    link.send.assert_not_called()
    runner.run.assert_awaited_once_with(ECHO)
    clock[0] += 2
    for _ in range(4):
        assert run(gw.cloud_once())
    assert not run(gw.cloud_once())
    assert runner.run.await_args_list == [call(ECHO), call(ECHO), call("请只回复数字 42")]
    assert [args.args[2:4] for args in link.send.await_args_list] == [("ctx-1", "5831"), ("ctx-2", "42")]
    assert gw.cloud.status()["counts"] == {"replied": 2}
    assert_scrubbed(gw)


@pytest.mark.parametrize("state", ["running", "sending"])
def test_restart_never_replays_in_flight_intent(rig, state):
    restart, runner, link, _ = rig
    gw = restart()
    ingest(gw, inbound(1))
    if state == "sending":
        assert run(gw.cloud_once())
    assert gw.cloud.claim()
    assert gw.cloud.status()["counts"] == {state: 1}
    gw = restart()
    assert gw.cloud.status()["counts"] == {"unknown": 1}
    assert gw.cloud.status()["last_error"] == "interrupted"
    assert not ingest(gw, inbound(1)) and not run(gw.cloud_once())
    assert runner.run.await_count == int(state == "sending")
    link.send.assert_not_called()
    assert_scrubbed(gw)


@pytest.mark.parametrize("error", ["approval", "unknown", "unavailable", "auth"])
def test_only_busy_retries(rig, error):
    restart, runner, link, clock = rig
    gw = restart()
    runner.run.side_effect = CloudError(error)
    ingest(gw, inbound(1))
    assert run(gw.cloud_once())
    clock[0] += 300
    assert not run(gw.cloud_once())
    state = "unknown" if error in ("approval", "unknown") else "failed"
    assert gw.cloud.status()["counts"] == {state: 1}
    assert gw.cloud.status()["last_error"] == error
    runner.run.assert_awaited_once()
    link.send.assert_not_called()
    assert_scrubbed(gw)


@pytest.mark.parametrize("exc", [ILinkError, SessionExpired])
def test_weixin_timeout_never_resends(rig, exc):
    restart, runner, link, _ = rig
    gw = restart()
    link.send.side_effect = exc()
    ingest(gw, inbound(1))
    assert run(gw.cloud_once()) and run(gw.cloud_once())
    if exc is SessionExpired:
        assert gw.poll_state == "expired"
    gw = restart()
    assert not ingest(gw, inbound(1)) and not run(gw.cloud_once())
    assert gw.cloud.status()["counts"] == {"unknown": 1}
    assert gw.cloud.status()["last_error"] == "send"
    link.send.assert_awaited_once()
    runner.run.assert_awaited_once()
    assert_scrubbed(gw)


@pytest.mark.parametrize("shutdown", [False, True])
def test_single_flight_disconnect_and_cancellation(rig, shutdown):
    restart, runner, link, _ = rig
    gw = restart()
    ingest(gw, inbound(1))
    entered, release = asyncio.Event(), asyncio.Event()

    async def waiting(text):
        entered.set()
        await release.wait()
        return "5831"

    async def exercise():
        runner.run.side_effect = waiting
        first = asyncio.create_task(gw.cloud_once())
        await asyncio.wait_for(entered.wait(), 1)
        assert not gw.change_lock.locked()
        assert not await asyncio.wait_for(gw.cloud_once(), 1)
        if shutdown:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert gw.cloud.status()["last_error"] == "interrupted"
        else:
            gw.store.forget()
            gw.store.bind({**OWNER, "bot_id": "other@im.bot"})
            release.set()
            assert await first
            assert gw.cloud.status()["counts"] == {}
        assert not await gw.cloud_once()

    run(exercise())
    runner.run.assert_awaited_once()
    link.send.assert_not_called()
    assert_scrubbed(gw)


@pytest.mark.parametrize("change", ["target", "owner", "bot", "off"])
def test_new_destination_or_shutdown_cannot_receive_old_result(rig, change):
    restart, runner, link, _ = rig
    gw = restart()
    ingest(gw, inbound(1))
    assert run(gw.cloud_once())
    if change == "target":
        runner.thread_id = str(uuid4())
    elif change == "off":
        CloudQueue.stop_route(gw.store)
    else:
        with gw.store.db:
            field = "user_id" if change == "owner" else "bot_id"
            gw.store.put("account", {**OWNER, field: "other"})
    gw = restart()
    assert not run(gw.cloud_once())
    assert gw.cloud.status()["last_error"] == "route_changed"
    link.send.assert_not_called()
    assert_scrubbed(gw)


def test_review_tightening_and_expiry(rig):
    restart, runner, link, clock = rig
    gw = restart("auto")
    first, second = ingest(gw, inbound(1, QUERY), inbound(2, "删除数据并通知团队"))
    gw = restart()
    assert [item["id"] for item in gw.cloud.status()["pending"]] == [first, second]
    assert not run(gw.cloud_once())
    gw.cloud.decide(first, True)
    gw = restart()
    assert gw.cloud.status()["counts"] == {"queued": 1, "review": 1}
    clock[0] += WAIT_LIMIT
    with pytest.raises(StateError):
        gw.cloud.decide(second, True)
    assert not run(gw.cloud_once())
    gw.store.cleanup()
    assert gw.cloud.status()["counts"] == {"failed": 2}
    assert gw.cloud.status()["last_error"] == "expired"
    assert_scrubbed(gw)
    clock[0] += TTL
    gw.store.cleanup()
    assert gw.cloud.status()["counts"] == {}
    runner.run.assert_not_called()
    link.send.assert_not_called()


def test_busy_expiry_and_backoff_bound(rig):
    restart, runner, _, clock = rig
    gw = restart()
    runner.run.side_effect = CloudError("busy")
    ingest(gw, inbound(1))
    for delay in (2, 4, 8, 16, 32, 60, 60):
        assert run(gw.cloud_once())
        clock[0] += delay - 1
        assert not run(gw.cloud_once())
        clock[0] += 1
    clock[0] += WAIT_LIMIT
    assert not run(gw.cloud_once())
    assert gw.cloud.status()["last_error"] == "expired"
    assert_scrubbed(gw)


def test_switching_transport_retains_dedupe_and_subscriptions(rig):
    restart, runner, link, _ = rig
    gw = restart()
    ingest(gw, inbound(1))
    CloudQueue.stop_route(gw.store)
    gw.store.subscribe("codex", "url", "secret", "active-sub")
    assert not gw.store.receive(OWNER, "c", [inbound(1)], ROUTES)
    with pytest.raises(ValueError, match="订阅"):
        CloudQueue(gw.store, runner, "review")
    assert gw.store.active("codex")["id"] == "active-sub"
    assert len(gw.store.receive(OWNER, "c", [inbound(2)], ROUTES)) == 1
    assert not ingest(gw, inbound(2))
    link.send.assert_not_called()


def test_no_replay_of_backlog_and_transactional_cursor(rig, monkeypatch):
    restart, _, _, _ = rig
    gw = restart()
    assert not ingest(gw, inbound(1, sent_ms=gw.cloud.start_ms - 1))
    original = gw.store.put

    def fail_commit(name, value):
        if name == "cursor":
            raise OSError()
        original(name, value)

    monkeypatch.setattr(gw.store, "put", fail_commit)
    with pytest.raises(OSError):
        gw.store.receive(OWNER, "cursor2", [inbound(2)], ROUTES, gw.cloud)
    assert gw.store.get("cursor") == "cursor"
    assert gw.cloud.status()["counts"] == {}


@pytest.mark.parametrize("content", ["密码：value", "密钥是sk-1234567890abc", "记录Bearer example"])
def test_sensitive_input_and_output_do_not_pass(rig, content):
    restart, runner, link, _ = rig
    gw = restart("auto")
    ingest(gw, inbound(1, content), inbound(2, QUERY))
    runner.run.return_value = "答复" * 1200 + content
    assert run(gw.cloud_once())
    assert not run(gw.cloud_once())
    runner.run.assert_awaited_once_with(QUERY)
    assert gw.cloud.status()["counts"] == {"failed": 2}
    assert gw.cloud.status()["last_error"] == "unsafe"
    link.send.assert_not_called()
    assert_scrubbed(gw)


def test_echo_mismatch_never_sends_arbitrary_cloud_text(rig):
    restart, runner, link, _ = rig
    gw = restart()
    ingest(gw, inbound(1))
    runner.run.return_value = "5831 以及其他内容"
    assert run(gw.cloud_once()) and not run(gw.cloud_once())
    assert gw.cloud.status()["last_error"] == "mismatch"
    link.send.assert_not_called()
    assert_scrubbed(gw)


def test_reply_shortened_without_fragmentation(rig):
    restart, runner, link, _ = rig
    gw = restart("auto")
    ingest(gw, inbound(1, QUERY))
    runner.run.return_value = "长" * (MAX_REPLY + 1)
    assert run(gw.cloud_once()) and run(gw.cloud_once())
    link.send.assert_awaited_once()
    answer = link.send.await_args.args[3]
    assert len(answer) == MAX_REPLY and "完整结果" in answer
    assert_scrubbed(gw)


@pytest.mark.parametrize(
    "override",
    [
        {"GATEWAY_MODE": "demo"},
        {"AGENTS": "other"},
        {"STATE_DIR": ""},
        {"CODEX_CLOUD_MODE": "on"},
        {"CODEX_CLOUD_THREAD_ID": "--last"},
        {"CODEX_CLOUD_HOME": ""},
        {"CODEX_CLOUD_BIN": "codex"},
    ],
)
def test_invalid_config_never_falls_back_to_other_mode(tmp_path, override):
    cfg = config(tmp_path)
    with pytest.raises(ValueError):
        create_app({**cfg, **override})
    assert not (tmp_path / "state").exists()


def config(tmp_path):
    return {
        "GATEWAY_MODE": "live",
        "AGENTS": "codex",
        "STATE_DIR": str(tmp_path / "state"),
        "DATA_KEY": Fernet.generate_key().decode(),
        "ADMIN_KEY": "x" * 32,
        "PUBLIC_URL": "http://127.0.0.1:3000",
        "CODEX_CLOUD_MODE": "review",
        "CODEX_CLOUD_THREAD_ID": str(uuid4()),
        "CODEX_CLOUD_HOME": str(tmp_path),
        "CODEX_CLOUD_BIN": str(tmp_path / "not-a-real-command"),
    }


def test_process_lock_exclusive_until_shutdown_and_off_by_default(tmp_path):
    cfg = config(tmp_path)
    with TestClient(create_app(cfg, workers=False)) as first:
        with pytest.raises(ValueError, match="数据目录"):
            create_app(cfg, workers=False)
        gw = first.app.state.gateway
        assert first.portal.call(gw.dispatch, "events/list", {}) == {"events": []}
        gw.store.bind(OWNER)
        ingest(gw, inbound(1))
    del cfg["CODEX_CLOUD_MODE"]
    with TestClient(create_app(cfg, workers=False)) as second:
        gw = second.app.state.gateway
        assert gw.cloud is None and gw.event_routes == ROUTES
        assert gw.store.get("account") == OWNER
        assert_scrubbed(gw)


def test_cloud_cannot_silently_remove_other_live_subscriptions(tmp_path):
    cfg = config(tmp_path)
    combined = {**cfg, "AGENTS": "codex,research"}
    with TestClient(create_app(combined, workers=False)) as first:
        first.app.state.gateway.store.subscribe("research", "url", "secret", "preserve-me")
    with pytest.raises(ValueError, match="保留已有"):
        create_app(cfg, workers=False)
    with TestClient(create_app(combined, workers=False)) as second:
        assert second.app.state.gateway.store.active("research")["id"] == "preserve-me"


@pytest.mark.parametrize("switch", ["bot", "thread", "renew"])
def test_expiry_history_is_scoped_without_losing_deduplication(rig, switch):
    restart, runner, _, clock = rig
    gw = restart()
    (mid,) = ingest(gw, inbound(73))
    clock[0] += WAIT_LIMIT + 1
    gw.store.cleanup()
    if switch == "thread":
        runner.thread_id = str(uuid4())
        gw = restart()
    elif switch == "bot":
        gw.store.renew(dict(OWNER, bot_id="replacement@im.bot"))
    else:
        gw.store.renew(OWNER)
    row = gw.store.db.execute("SELECT state,error,data FROM cloud_jobs WHERE id=?", (mid,)).fetchone()
    assert tuple(row) == ("failed", "expired" if switch == "renew" else "route_changed", None)
    assert not ingest(gw, inbound(73))
