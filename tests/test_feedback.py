"""Exercise the actual concurrent workers with synthetic owner, Weixin and Cloud."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from timed_replies import timed_body

from gateway import feedback, store
from gateway.cloud_cli import CloudError
from gateway.cloud_queue import CloudQueue
from gateway.ilink import ILink, ILinkError, SessionExpired
from gateway.protocol import Gateway
from gateway.store import Store

OWNER = {"user_id": "user@im.wechat", "bot_id": "bot@im.bot"}
PRIVATE = "不可回显的测试资料"


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setattr(feedback, "BLOCKED_AFTER", 0.025)
    monkeypatch.setattr(feedback, "TYPING_RETRY", 0.02)
    monkeypatch.setattr(feedback, "TYPING_INTERVAL", 0.07)
    db = Store(":memory:", Fernet.generate_key())
    db.bind(OWNER)
    runner = SimpleNamespace(thread_id=str(uuid4()), run=AsyncMock(return_value="最终答案"))
    cloud = CloudQueue(db, runner, "auto", natural=True, production=True)
    ilink = AsyncMock(spec=ILink)
    ilink.typing_ticket.return_value = "mock"
    ilink.typing.return_value = True
    device = SimpleNamespace(state="signed_in", reject_login=lambda: None)
    gw = Gateway(db, ("codex",), None, ilink, cloud=cloud, device=device)
    gw.enable_feedback()
    yield gw
    db.db.close()


def incoming(n, text=PRIVATE, **kwargs):
    return dict(id=str(n), sender=OWNER["user_id"], context=f"ctx-{n}", text=text, **kwargs)


async def poll(gw, *msgs):
    gw.ilink.poll.return_value = ("cursor", list(msgs))
    assert await gw.poll_once()


def messages(gw, context=None):
    calls = gw.ilink.send.await_args_list
    assert all(call.args[1] == OWNER["user_id"] for call in calls)
    return [call.args[3] for call in calls if not context or call.args[2] == context]


async def until(condition, limit=1.5):
    async with asyncio.timeout(limit):
        while not condition():
            await asyncio.sleep(0.002)


@asynccontextmanager
async def workers(gw):
    tasks = [
        asyncio.create_task(c)
        for c in (
            gw.cloud_loop("run"),
            gw.cloud_loop("send"),
            gw.feedback.loop(),
            gw.feedback.typing_loop(),
        )
    ]
    try:
        await asyncio.sleep(0.005)
        yield
        assert not any(t.done() for t in tasks)
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def test_native_typing_starts_refreshes_and_stops_without_receipt_or_label(gateway):
    gw = gateway

    async def scenario():
        done = asyncio.Event()

        async def run(text, on_stage):
            on_stage("tool")
            await done.wait()
            return "最终答案"

        gw.cloud.runner.run.side_effect = run
        async with workers(gw):
            await poll(gw, incoming(1), incoming(1))
            await until(lambda: gw.ilink.typing.await_count >= 2, 0.5)
            gw.ilink.typing_ticket.assert_awaited_once_with(OWNER, "ctx-1")
            assert all(c == call(OWNER, "mock", True) for c in gw.ilink.typing.await_args_list)
            assert gw.feedback.last_typing_ok is True
            assert not messages(gw)

            await poll(gw, incoming(2, "进度"))
            await until(lambda: messages(gw, "ctx-2"))
            status = messages(gw, "ctx-2")[0]
            assert "使用工具" in status and PRIVATE not in status
            assert "本次任务耗时" not in status
            assert not messages(gw, "ctx-1")
            done.set()
            await until(lambda: gw.cloud.status()["counts"] == {"replied": 2})
            await until(lambda: gw.ilink.typing.await_args == call(OWNER, "mock", False))
            count = gw.ilink.typing.await_count
            await asyncio.sleep(feedback.TYPING_INTERVAL * 1.5)
            assert gw.ilink.typing.await_count == count
            first, answer = messages(gw)
            assert first == status and timed_body(answer) == "最终答案"
            gw.cloud.runner.run.assert_awaited_once()

    asyncio.run(scenario())


def test_queued_turns_are_silent_and_get_individual_tickets_only_when_running(gateway):
    gw = gateway

    async def scenario():
        release = [asyncio.Event() for _ in range(3)]
        contexts = [f"ctx-{n}" for n in (1, 2, 3)]

        async def run(text, on_stage):
            await release[int(text) - 1].wait()
            return f"已处理 {text}"

        gw.cloud.runner.run.side_effect = run
        gw.ilink.typing_ticket.side_effect = [f"ticket-{n}" for n in (1, 2, 3)]
        async with workers(gw):
            await poll(gw, *(incoming(n, str(n)) for n in (1, 2, 3)))
            await until(lambda: gw.ilink.typing.await_count >= 2)
            assert not messages(gw)
            assert "排队 2 个" in gw.feedback.summary()
            for n, event in enumerate(release, 1):
                await until(lambda n=n: gw.ilink.typing.await_args == call(OWNER, f"ticket-{n}", True))
                assert gw.cloud.runner.run.await_count == n
                assert gw.ilink.typing_ticket.await_args_list == [call(OWNER, ctx) for ctx in contexts[:n]]
                event.set()
            await until(lambda: gw.cloud.status()["counts"] == {"replied": 3})
            await until(lambda: gw.ilink.typing.await_args == call(OWNER, "ticket-3", False))
            assert [c.args[1] for c in gw.ilink.typing.await_args_list if not c.args[-1]] == [
                "ticket-1",
                "ticket-2",
                "ticket-3",
            ]
            assert [timed_body(m) for m in messages(gw)] == ["已处理 1", "已处理 2", "已处理 3"]

    asyncio.run(scenario())


def test_slow_result_delivery_does_not_delay_next_cloud_run(gateway):
    gw = gateway

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await release.wait()

        gw.ilink.send.side_effect = send
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(started.is_set)
            await poll(gw, incoming(2))
            await until(lambda: gw.cloud.runner.run.await_count == 2, 0.4)
            assert gw.cloud.status()["counts"] == {"sending": 1, "ready": 1}
            release.set()
            await until(lambda: len(messages(gw)) == 2)
            assert [timed_body(m) for m in messages(gw)] == ["最终答案", "最终答案"]

    asyncio.run(scenario())


def test_attachment_receipt_and_status_during_busy_avoid_model_preserve_pending(gateway):
    gw = gateway

    async def scenario():
        go = asyncio.Event()

        async def run(text, on_stage):
            await go.wait()
            return "done"

        gw.cloud.runner.run.side_effect = run
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: gw.ilink.typing.await_count)
            await poll(gw, incoming(2, "", attachments=[{"kind": "image", "param": "private-file"}]))
            await until(lambda: messages(gw, "ctx-2"), 0.45)
            assert "已收到 1 个附件的信息" in messages(gw, "ctx-2")[0]
            assert "提问后才下载" in messages(gw, "ctx-2")[0]
            await poll(gw, incoming(3, "/status"))
            await until(lambda: messages(gw, "ctx-3"), 0.45)
            assert "1 个附件等你提问，尚未下载" in messages(gw, "ctx-3")[0]
            assert all("本次任务耗时" not in m for m in messages(gw))
            assert gw.cloud.status()["media"]["count"] == 1 and gw.cloud.runner.run.await_count == 1
            gw.ilink.download_media.assert_not_awaited()
            go.set()
            await until(lambda: messages(gw, "ctx-1"))
            assert [timed_body(m) for m in messages(gw, "ctx-1")] == ["done"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("prompt", "reply"), [("只回复 1234", "1234"), ("仅回复 好", "好"), ("请只回复 确认", "确认")]
)
def test_feedback_does_not_break_exact_reply_or_add_extra_text(gateway, prompt, reply):
    gw = gateway

    async def scenario():
        async def slow(text, on_stage):
            await asyncio.sleep(0.13)
            return reply

        gw.cloud.runner.run.side_effect = slow
        async with workers(gw):
            await poll(gw, incoming(1, prompt))
            await until(lambda: messages(gw))
            assert messages(gw) == [reply]

    asyncio.run(scenario())


@pytest.mark.parametrize("missing", [True, False])
def test_indicator_retry_uses_fresh_ticket_without_resubmitting_or_chat_fallback(gateway, missing):
    gw = gateway

    async def scenario():
        async def turn(*args, **kwargs):
            await until(lambda: call(OWNER, "fresh", True) in gw.ilink.typing.await_args_list)
            return "ok"

        gw.cloud.runner.run.side_effect = turn
        gw.ilink.typing_ticket.side_effect = [None if missing else "stale", "fresh"]
        gw.ilink.typing.side_effect = lambda account, ticket, active: ticket == "fresh"
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: messages(gw))
            await until(lambda: gw.ilink.typing.await_args == call(OWNER, "fresh", False))
            assert gw.ilink.typing_ticket.await_args_list == [call(OWNER, "ctx-1")] * 2
            assert [timed_body(m) for m in messages(gw)] == ["ok"]
            gw.cloud.runner.run.assert_awaited_once()

    asyncio.run(scenario())


def test_unsupported_indicator_is_silent_and_final_still_arrives(gateway):
    gw = gateway

    async def scenario():
        async def turn(*args, **kwargs):
            await until(lambda: gw.ilink.typing_ticket.await_count >= 2)
            return "ok"

        gw.cloud.runner.run.side_effect = turn
        gw.ilink.typing_ticket.return_value = None
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: gw.cloud.status()["counts"] == {"replied": 1})
            attempts = gw.ilink.typing_ticket.await_count
            await asyncio.sleep(0.12)
            assert gw.feedback.last_typing_ok is False
            assert gw.ilink.typing_ticket.await_count == attempts
            assert [timed_body(m) for m in messages(gw)] == ["ok"]
            gw.ilink.typing.assert_not_called()
            gw.cloud.runner.run.assert_awaited_once()

    asyncio.run(scenario())


def test_session_expiry_and_disconnect_kill_progress(gateway):
    gw = gateway

    async def scenario():
        release = asyncio.Event()

        async def run(text, on_stage):
            await release.wait()
            return "never send this"

        gw.cloud.runner.run.side_effect = run
        gw.ilink.send.side_effect = SessionExpired()
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: gw.ilink.typing.await_count)
            await poll(gw, incoming(2, "进度"))
            await until(lambda: gw.poll_state == "expired")
            assert gw.feedback.active is None and gw.feedback.last_typing_ok is None
            count = gw.ilink.typing.await_count
            gw.revoke_media()
            gw.generation += 1
            gw.store.forget()
            release.set()
            await asyncio.sleep(0.12)
            assert gw.ilink.typing.await_count == count
            assert len(messages(gw)) == 1 and not messages(gw, "ctx-1")

    asyncio.run(scenario())


def test_busy_backoff_is_short_and_silent_until_status_query(gateway, monkeypatch):
    gw = gateway
    clock = [store.now()]
    monkeypatch.setattr(store, "now", lambda: clock[0])
    gw.cloud.runner.run.side_effect = CloudError("busy")

    async def scenario():
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: gw.cloud.runner.run.await_count == 1)
            for delay in (2, 4, 8, 8, 8, 8):
                clock[0] += delay - 1
                assert not await gw.cloud_once("run")
                clock[0] += 1
                assert await gw.cloud_once("run")
            await asyncio.sleep(0.06)
            assert not messages(gw)
            await poll(gw, incoming(2, "进度"))
            await until(lambda: messages(gw))
            assert "原会话" in messages(gw, "ctx-2")[0] and not messages(gw, "ctx-1")
            assert "本次任务耗时" not in messages(gw, "ctx-2")[0]
            gw.ilink.typing.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["approval", "unavailable", "unknown"])
def test_one_uncertain_outcome_notice_with_no_replay(gateway, failure):
    gw = gateway
    gw.cloud.runner.run.side_effect = CloudError(failure)

    async def scenario():
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: messages(gw))
            await poll(gw, incoming(1))
            await asyncio.sleep(0.12)
            assert len(messages(gw)) == 1 and PRIVATE not in messages(gw)[0]
            assert timed_body(messages(gw)[0]).endswith(feedback.FAILURES[failure])
            assert gw.cloud.runner.run.await_count == 1

    asyncio.run(scenario())


def test_review_and_sensitive_are_not_reported_as_processing(gateway):
    gw = gateway

    async def scenario():
        async with workers(gw):
            await poll(gw, incoming(1, "查看 https://example.invalid"), incoming(2, "请删除一个文件"))
            await until(lambda: len(messages(gw)) == 2)
            assert "待审核" in messages(gw, "ctx-1")[0]
            assert "原 Codex 会话" in messages(gw, "ctx-2")[0]
            assert all("正在处理" not in text for text in messages(gw))
            assert all("本次任务耗时" not in text for text in messages(gw))
            gw.ilink.typing_ticket.assert_not_called()
            gw.ilink.typing.assert_not_called()
            gw.cloud.runner.run.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("disconnect", [True, False])
def test_late_ticket_after_completion_or_disconnect_cannot_start_typing(gateway, disconnect):
    gw = gateway

    async def scenario():
        release_ticket = asyncio.Event()
        release_turn = asyncio.Event()

        async def ticket(account, context):
            await release_ticket.wait()
            return "stale"

        async def run(*args, **kwargs):
            await release_turn.wait()
            return "结束"

        gw.ilink.typing_ticket.side_effect = ticket
        gw.cloud.runner.run.side_effect = run
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: gw.ilink.typing_ticket.await_count == 1)
            if disconnect:
                gw.generation += 1
                gw.revoke_media()
                gw.store.forget()
                gw.store.bind(OWNER)
            release_turn.set()
            await until(lambda: not gw.cloud_lock.locked())
            if not disconnect:
                await until(lambda: messages(gw))
            release_ticket.set()
            await asyncio.sleep(0.08)
            gw.ilink.typing.assert_not_called()
            assert [timed_body(m) for m in messages(gw)] == ([] if disconnect else ["结束"])

    asyncio.run(scenario())


def test_shutdown_attempts_cancel_even_if_start_was_in_flight(gateway):
    gw = gateway

    async def scenario():
        async def typing(account, ticket, active):
            if active:
                await asyncio.Event().wait()
            return True

        async def run(*args, **kwargs):
            await asyncio.Event().wait()

        gw.ilink.typing.side_effect = typing
        gw.cloud.runner.run.side_effect = run
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: gw.ilink.typing.await_count == 1)
        assert gw.ilink.typing.await_args_list == [call(OWNER, "mock", True), call(OWNER, "mock", False)]
        assert not messages(gw)

    asyncio.run(scenario())


def test_stale_error_does_not_expire_renewed_binding(gateway):
    gw = gateway

    async def scenario():
        async def invalidate(*args, **kwargs):
            gw.generation += 1
            gw.revoke_media()
            raise SessionExpired()

        gw.ilink.send.side_effect = invalidate
        async with workers(gw):
            await poll(gw, incoming(1, "查看 https://example.invalid"))
            await until(lambda: gw.generation == 1)
            assert gw.poll_state == "online"
            gw.ilink.send.side_effect = None
            await poll(gw, incoming(2))
            await until(lambda: messages(gw, "ctx-2"))
            assert [timed_body(m) for m in messages(gw, "ctx-2")] == ["最终答案"]
            assert gw.poll_state == "online"

    asyncio.run(scenario())


@pytest.mark.parametrize("delivery", ["ok", "timeout", "error"])
def test_paused_login_sends_one_notice_and_expired_task_stays_silent(gateway, monkeypatch, delivery):
    gw = gateway
    clock = [store.now()]
    monkeypatch.setattr(store, "now", lambda: clock[0])
    monkeypatch.setattr(feedback, "SEND_LIMIT", 0.02)
    gw.device.state = "signed_out"

    async def scenario():
        async def send(*args, **kwargs):
            if delivery == "timeout":
                await asyncio.sleep(5)
            if delivery == "error":
                raise ILinkError("do not forward")

        gw.ilink.send.side_effect = send
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: messages(gw))
            assert "登录" in messages(gw)[0]
            assert "本次任务耗时" not in messages(gw)[0]
            await poll(gw, incoming(1))
            await asyncio.sleep(0.09)
            assert not gw.change_lock.locked()
            await poll(gw, incoming(2))
            clock[0] += store.CLOUD_WAIT_LIMIT
            gw.store.cleanup()
            await asyncio.sleep(0.08)
            assert len(messages(gw)) == 1
            gw.ilink.typing_ticket.assert_not_called()
            gw.cloud.runner.run.assert_not_called()

    asyncio.run(scenario())


def test_login_check_resolves_silently_before_start(gateway):
    gw = gateway
    gw.device.state = "checking"

    async def scenario():
        async with workers(gw):
            await poll(gw, incoming(1))
            await asyncio.sleep(feedback.BLOCKED_AFTER * 2)
            assert not messages(gw)
            gw.ilink.typing_ticket.assert_not_called()
            gw.device.state = "signed_in"
            gw.wake()
            await until(lambda: messages(gw))
            await asyncio.sleep(feedback.BLOCKED_AFTER * 2)
            assert [timed_body(m) for m in messages(gw)] == ["最终答案"]

    asyncio.run(scenario())


def test_login_lost_during_run_issues_one_actionable_notice_then_recovers(gateway):
    gw = gateway
    gw.device.reject_login = lambda: setattr(gw.device, "state", "signed_out")
    gw.cloud.runner.run.side_effect = [CloudError("auth"), "已恢复"]

    async def scenario():
        async with workers(gw):
            await poll(gw, incoming(1))
            await until(lambda: messages(gw))
            assert "登录" in messages(gw)[0]
            assert "本次任务耗时" not in messages(gw)[0]
            gw.device.state = "signed_in"
            gw.wake()
            await until(lambda: gw.cloud.status()["counts"] == {"replied": 1})
            assert [timed_body(m) for m in messages(gw)[1:]] == ["已恢复"]

    asyncio.run(scenario())


def test_stage_data_never_flows_into_progress(gateway):
    gw = gateway

    async def scenario():
        await poll(gw, incoming(1))
        row, data = gw.cloud.claim(lane="run")
        gw.feedback.start(row["id"], data)
        gw.feedback.stage("tool")
        gw.feedback.stage("PRIVATE CREDENTIAL OR PROMPT")
        status = gw.feedback.summary()
        assert "PRIVATE" not in status and "工具" in status
        gw.feedback.batch = "mock"
        gw.av = SimpleNamespace(delivered="mock")
        assert "音视频已交给接收器" in gw.feedback.summary()

    asyncio.run(scenario())


def test_finished_task_is_never_reported_as_active(gateway):
    gw = gateway

    async def scenario():
        await poll(gw, incoming(1))
        await gw.cloud_once("run")
        assert not messages(gw)
        await gw.cloud_once("send")
        await poll(gw, incoming(2, "任务进度"))
        await gw.cloud_once("send")
        answer, status = messages(gw)
        assert timed_body(answer) == "最终答案"
        assert "没有正在" in status and "本次任务耗时" not in status

    asyncio.run(scenario())


def test_failure_time_frozen_before_notification(gateway, monkeypatch):
    from gateway import cloud_queue

    gw = gateway
    clock = [1_900_000_000_000]
    monkeypatch.setattr(cloud_queue, "_now_ms", lambda: clock[0])

    async def scenario():
        gw.cloud.runner.run.side_effect = CloudError("unavailable")
        await poll(gw, incoming(1))
        clock[0] += 2_730
        assert await gw.cloud_once("run")
        clock[0] += 5_600
        await gw.feedback.failed(*gw.feedback.failures.popleft())
        [answer] = messages(gw)
        assert answer.endswith("⏱ 本次任务耗时 2.7 秒")

    asyncio.run(scenario())
