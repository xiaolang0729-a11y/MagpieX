"""Single-owner schedules, disposable clock/DB and local SQL callback only."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet

from gateway import schedules, store
from gateway.schedules import DAY, GRACE, KEY, WEEK, ScheduleBook
from gateway.store import StateError, Store


def shanghai(value):
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone(timedelta(hours=8))).timestamp())


START = shanghai("2026-12-26 21:23:46")  # Saturday
OWNER = {"user_id": "owner", "bot_id": "bot"}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    now = [START]
    monkeypatch.setattr(store, "now", lambda: now[0])
    key = Fernet.generate_key()
    path = tmp_path / "test.db"
    db = Store(path, key)
    db.bind(OWNER)
    with db.db:
        db.put("cloud_route", {"target": "pinned"})
    yield ScheduleBook(db, "pinned"), db, now, path, key
    db.db.close()


def new_job(db, *, state="queued", ambiguous=False):
    def enqueue(sid, text, source):
        mid = store.new_id("job")
        db.db.execute(
            """INSERT INTO cloud_jobs (id,source,data,created,updated,state,due,error,approved)
               VALUES (?,?,?,?,?,?,?,NULL,1)""",
            (
                mid,
                source,
                db.seal({"schedule_id": sid, "text": text}),
                store.now(),
                store.now(),
                state,
                store.now(),
            ),
        )
        return None if ambiguous else mid

    return Mock(side_effect=enqueue)


def apply(book, proposal):
    assert isinstance(proposal, dict)
    with book.db:
        return book.apply(proposal)


@pytest.mark.parametrize(
    "when,next_at,period",
    [
        ("每天 21:24", "2026-12-26 21:24", DAY),
        ("每天21:23", "2026-12-27 21:23", DAY),
        ("每日 9：00", "2026-12-27 09:00", DAY),
        ("每周一 09:00", "2026-12-28 09:00", WEEK),
        ("每周六 21:23", "2027-01-02 21:23", WEEK),
        ("每周六 21:59", "2026-12-26 21:59", WEEK),
        ("每周天 00:00", "2026-12-27 00:00", WEEK),
        ("明天 09:05", "2026-12-27 09:05", 0),
        ("后天 21:00", "2026-12-28 21:00", 0),
        ("今天 23:58", "2026-12-26 23:58", 0),
        ("2028-02-29 09:10", "2028-02-29 09:10", 0),
        ("10分钟后", "2026-12-26 21:33:46", 0),
        ("4 小时后", "2026-12-27 01:23:46", 0),
    ],
)
def test_proposal_never_arms_a_job_without_approval(rig, when, next_at, period):
    book, db, now, _, _ = rig
    pending = book.propose(f"定时 {when} 提醒我散步")
    assert pending["due"] == shanghai(next_at)
    assert pending["period"] == period
    assert "提醒我散步" in book.describe(pending)
    assert "北京时间" in book.describe(pending)
    assert "本人微信" in book.describe(pending)
    assert book.count() == 0 and book.next_delay() == 60 and db.get(KEY) is None
    now[0] = pending["due"]
    callback = Mock()
    assert not book.tick(callback)
    callback.assert_not_called()
    with pytest.raises(StateError):
        apply(book, pending)


@pytest.mark.parametrize(
    "text",
    [
        "今天 10:00 看书",
        "2026-02-29 10:00 看书",
        "明天 24:00 看书",
        "明天 09:60 看书",
        "00分钟后 看书",
        "明天 9:9 看书",
        "每天 09:00 ",
        "每周八 09:00 看书",
        "10分钟后 删除文件",
        "10分钟后 设备码: 测试",
        "10分钟后 发给客户",
        "10分钟后 /codex 帮忙",
        "10分钟后 批准处理",
        "10分钟后 积分\u200b答疑",
        "10分钟后 " + "长" * 501,
    ],
)
def test_invalid_or_unsafe_actions_do_not_enqueue_or_echo_private_text(rig, text):
    book, db, _, _, _ = rig
    notice = book.propose("定时 " + text)
    assert isinstance(notice, str) and text not in notice
    assert db.get(KEY) is None
    assert book.propose("请帮我分析定时流程") is None
    assert book.propose("暂停音乐") is None


def test_persistence_atomic_dispatch_duplicate_and_recovery(rig):
    book, db, now, path, key = rig
    cmd = "定时 1分钟后 这段文本仅在加密区"
    action = book.propose(cmd)
    assert "已创建" in apply(book, action)
    assert book.count() == 1 and book.next_delay() == 60
    assert not isinstance(book.propose(cmd), dict)
    assert action["text"].encode() not in path.read_bytes()
    assert b"owner" not in path.read_bytes()
    with pytest.raises(StateError):
        apply(book, action)
    now[0] += 59
    assert book.next_delay() == 1 and not book.tick(Mock())
    now[0] += 1

    def crash(*args):
        new_job(db)(*args)
        raise RuntimeError("before commit")

    with pytest.raises(RuntimeError):
        book.tick(crash)
    assert db.db.execute("SELECT count(*) FROM cloud_jobs").fetchone()[0] == 0
    assert book.count() == 1
    db.db.close()
    db2 = Store(path, key)
    try:
        recovered = ScheduleBook(db2, "pinned")
        callback = new_job(db2)
        prior = db2.get(KEY)
        ids = recovered.tick(callback)
        assert len(ids) == 1 and recovered.count() == 0
        assert "排队中" in recovered.propose("定时列表")
        assert not recovered.tick(callback)
        # Existing outbox source is also a replay fence even if only clock metadata rolls back.
        with db2.db:
            db2.put(KEY, prior)
        assert not recovered.tick(callback)
        callback.assert_called_once()
        assert callback.call_args.args[:2] == (action["id"], action["text"])
        with db2.db:
            db2.db.execute("UPDATE cloud_jobs SET state='unknown' WHERE id=?", (ids[0],))
        assert "待核实" in recovered.propose("定时列表")
        assert not recovered.tick(callback)
        callback.assert_called_once()
    finally:
        db2.db.close()


def test_nested_apply_does_not_commit_the_approval_receipt(rig):
    book, db, *_ = rig
    action = book.propose("定时 明天 09:00 复盘")
    with pytest.raises(RuntimeError), db.db:
        db.put("synthetic_control", "confirmed")
        book.apply(action)
        raise RuntimeError("rollback")
    assert not book.count() and not db.get("synthetic_control")


def test_skip_stale_occurrences_and_never_catch_up_an_entire_backlog(rig):
    book, db, now, *_ = rig
    once = book.propose("定时 1分钟后 提醒我喝水")
    apply(book, once)
    repeat = book.propose("定时 每天 21:25 复盘")
    apply(book, repeat)
    callback = new_job(db)
    now[0] = repeat["due"] + GRACE
    assert book.tick(callback) == [] and book.count() == 1
    callback.assert_not_called()
    assert "错过" in book.propose("定时列表")
    now[0] = repeat["due"] + DAY * 13 + GRACE - 1
    assert len(book.tick(callback)) == 1
    assert db.get(KEY)["tasks"][repeat["id"]]["due"] == repeat["due"] + DAY * 14
    assert not book.tick(callback)
    callback.assert_called_once()
    now[0] = repeat["due"] + DAY * 14
    assert len(book.tick(callback)) == 1
    assert (
        callback.call_count == 2
        and callback.call_args_list[0].args[2] != callback.call_args_list[1].args[2]
    )


def test_bounded_retry_only_before_enqueue_and_no_replay_on_ambiguous_return(rig):
    book, db, now, *_ = rig
    action = book.propose("定时 每天 21:24 提醒我喝水")
    apply(book, action)
    now[0] = action["due"]
    unavailable = Mock(return_value=None)
    for delay in (5, 20, 60):
        assert not book.tick(unavailable)
        assert book.next_delay() == delay
        now[0] += delay - 1
        assert not book.tick(unavailable)
        now[0] += 1
    for _ in range(5):
        book.tick(unavailable)
        now[0] += 1
    assert unavailable.call_count == 4
    assert "通道不可用" in book.propose("查看定时任务")
    now[0] = action["due"] + DAY
    ambiguous = new_job(db, ambiguous=True)
    assert len(book.tick(ambiguous)) == 1
    assert not book.tick(ambiguous)
    ambiguous.assert_called_once()


@pytest.mark.parametrize(
    "change", ["user_id", "bot_id", "bound_ms", "route", "wechat_expired", "cloud_auth_rejected"]
)
def test_no_enqueue_after_revocation_or_change_of_owner_bot_session(rig, change):
    book, db, now, *_ = rig
    action = book.propose("定时 1分钟后 介绍喝水的好处")
    apply(book, action)
    with db.db:
        if change in OWNER:
            db.put("account", {**OWNER, change: "new"})
        elif change == "route":
            db.put("cloud_route", {"target": "changed"})
        else:
            db.put(change, True)
    now[0] += 60
    callback = new_job(db)
    assert not book.tick(callback)
    callback.assert_not_called()
    if change not in {"wechat_expired", "cloud_auth_rejected"}:
        assert "喝水" not in book.propose("定时列表")
        with pytest.raises(StateError):
            apply(book, action)


@pytest.mark.parametrize("state", ["queued", "running", "ready", "sending", "replied"])
def test_cancel_targets_only_selected_unreleased_occurrence(rig, state):
    book, db, now, *_ = rig
    action = book.propose("定时 1分钟后 提醒我休息")
    apply(book, action)
    now[0] += 60
    callback = new_job(db, state=state)
    [mid] = book.tick(callback)
    other = callback("S123ABC", "different", "another-source")
    db.db.commit()
    pending = book.propose("取消定时 #" + action["id"].lower())
    assert "休息" in book.describe(pending)
    assert "已取消" in apply(book, pending)
    with pytest.raises(StateError):
        apply(book, pending)
    query = "SELECT state,data FROM cloud_jobs WHERE id=?"
    row = db.db.execute(query, (mid,)).fetchone()
    if state in {"sending", "replied"}:
        assert row["state"] == state
    else:
        assert row["state"] == "superseded" and row["data"] is None
    assert db.db.execute(query, (other,)).fetchone()["state"] == state


def test_pause_and_resume_cannot_reuse_an_old_proposal_or_fire_paused_times(rig):
    book, db, now, *_ = rig
    action = book.propose("定时 每周一 09:00 整理周报")
    apply(book, action)
    sid = action["id"]
    pending = book.propose("暂停定时 " + sid)
    with pytest.raises(StateError):
        apply(book, {**pending, "text": "other"})
    assert "已暂停" in apply(book, pending) and book.count() == 0
    now[0] = action["due"] + WEEK * 10 + 240
    enqueue = new_job(db)
    assert not book.tick(enqueue)
    assert "已恢复" in apply(book, book.propose(f"定时 恢复 {sid}"))
    assert book.count() == 1 and not book.tick(enqueue)
    with pytest.raises(StateError):
        apply(book, pending)
    now[0] = action["due"] + WEEK * 11
    assert book.tick(enqueue)
    assert "已暂停" in apply(book, book.propose("暂停定时 " + sid))
    assert db.db.execute("SELECT state FROM cloud_jobs").fetchone()[0] == "superseded"


def test_limit_and_list_size(rig):
    book, _, _, *_ = rig
    for i in range(schedules._LIMIT):
        apply(book, book.propose(f"定时 1分钟后 第{i}项" + ("人" * 450)))
    assert "上限" in book.propose("定时 1分钟后 另一个任务")
    assert len(book.propose("定时列表")) < 1500


def test_repeat_resume_same_id_skips_overdue_and_never_revives_superseded_job(rig):
    book, db, now, *_ = rig
    rule = "定时 每天 21:24 提醒我喝水"
    action = book.propose(rule)
    apply(book, action)
    sid = action["id"]
    callback = new_job(db)
    now[0] = action["due"]
    [first] = book.tick(callback)
    apply(book, book.propose(f"暂停定时 {sid}"))
    now[0] += 3 * DAY
    assert "相同任务" in book.propose(rule)
    apply(book, book.propose(f"恢复定时 {sid}"))
    assert not book.tick(callback)
    now[0] += DAY
    [second] = book.tick(callback)
    assert first != second and not book.tick(callback)
    assert callback.call_count == 2
    assert all(c.args[0] == sid for c in callback.call_args_list)
    assert callback.call_args_list[0].args[2] != callback.call_args_list[1].args[2]
    assert dict(db.db.execute("SELECT id,state FROM cloud_jobs")) == {first: "superseded", second: "queued"}


@pytest.mark.parametrize("text,ready", [("提醒我喝水", True), ("用一句话汇总科技新闻", False)])
def test_confirm_then_queue_scoped_owner_delivery_and_no_ambiguous_retry(rig, text, ready):
    from gateway.cloud_queue import CloudQueue

    _, db, now, *_ = rig
    cloud = CloudQueue(db, SimpleNamespace(thread_id="synthetic"), "auto", natural=True, production=True)
    cloud.enable_direct()

    def send(index, command):
        msgs = [{"id": str(index), "sender": OWNER["user_id"], "context": f"ctx-{index}", "text": command}]
        ids = db.receive(OWNER, f"cursor-{index}", msgs, ["codex"], cloud)
        assert len(ids) == 1
        row, data = cloud.claim(lane="send")
        assert row["id"] == ids[0]
        cloud.sent(row["id"], True)
        return data["answer"]

    assert "尚未执行" in send(1, "定时 1分钟后 " + text)
    assert not cloud.due() and not cloud.controls.book.count()
    pending = db.get("owner_approval")
    decision = "批准 " + pending["code"]
    assert "已创建" in send(2, decision)
    assert "已处理" in send(3, decision)
    assert cloud.controls.book.count() == 1
    now[0] += 60
    [mid] = cloud.due()
    assert not cloud.due()
    if not ready:
        assert cloud.claim(lane="send") is None
        row, data = cloud.claim(lane="run")
        assert row["id"] == mid and not data.get("direct_task") and "attachments" not in data
        assert data["text"] == text
        cloud.result(row, data, answer="这是简报")
    row, data = cloud.claim(lane="send")
    assert row["id"] == mid and data["context"] == "ctx-3"
    assert data["owner"] == OWNER["user_id"] and data["bot"] == OWNER["bot_id"]
    assert data["schedule_id"] == pending["action"]["id"]
    assert data["schedule_id"] in data["answer"]
    assert ("喝水" if ready else "这是简报") in data["answer"]
    cloud.sent(mid, False)
    assert not cloud.due() and cloud.claim(lane="send") is None
    assert "待核实" in send(4, "定时列表")
    db.forget()
    assert not db.get(KEY) and not db.get("push_route")


def test_local_reminders_survive_cloud_logout_but_queries_need_login(rig):
    book, db, now, *_ = rig
    reminder = book.propose("定时 1分钟后 提醒我喝水")
    query = book.propose("定时 1分钟后 整理行业消息")
    apply(book, reminder)
    apply(book, query)
    now[0] += 60
    callback = new_job(db)
    with db.db:
        db.put("cloud_auth_rejected", True)
    assert len(book.tick(callback)) == 1
    assert callback.call_args.args[0] == reminder["id"]
    with db.db:
        db.db.execute("DELETE FROM config WHERE k='cloud_auth_rejected'")
    assert not book.tick(callback, allow_queries=False)
    assert len(book.tick(callback)) == 1
    assert callback.call_args.args[0] == query["id"]


def test_signed_out_next_delay_skips_queries_but_keeps_local_reminder(rig):
    book, db, now, *_ = rig
    apply(book, book.propose("定时 1分钟后 整理行业消息"))
    apply(book, book.propose("定时 2分钟后 提醒我休息"))
    now[0] += 90
    assert book.next_delay() == 1
    assert book.next_delay(allow_queries=False) == 30
    with db.db:
        db.put("cloud_auth_rejected", True)
    assert book.next_delay() == 30
    now[0] += 30
    assert len(book.tick(new_job(db))) == 1
    assert book.next_delay() == 60
    now[0] += DAY
    assert book.next_delay() == 60
    with db.db:
        db.put("cloud_auth_rejected", False)
    assert not book.tick(new_job(db))
    assert "错过已跳过" in book.propose("定时列表")


def test_schedule_worker_wakes_on_login_and_runs_query_once(rig, monkeypatch):
    from gateway.cloud_queue import CloudQueue
    from gateway.protocol import Gateway

    _, db, now, *_ = rig
    cloud = CloudQueue(db, SimpleNamespace(thread_id="synthetic"), "auto", natural=True, production=True)
    cloud.enable_direct()
    gw = Gateway(db, ("codex",), None, None, cloud=cloud, device=SimpleNamespace(state="signed_out"))
    gw.poll_state = "online"
    book = cloud.controls.book
    apply(book, book.propose("定时 1分钟后 整理行业消息"))
    with db.db:
        cloud.controls.remember(OWNER, "synthetic-context")
    now[0] += 60
    waits = []

    async def wait_for_login(event, delay):
        waits.append(delay)
        assert not event.is_set()
        if len(waits) == 1:
            assert not cloud.status()["counts"]
            gw.device.state = "signed_in"
            gw.wake()
            assert event.is_set()
            return
        raise asyncio.CancelledError

    monkeypatch.setattr("gateway.protocol.wait_event", wait_for_login)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(gw.schedule_loop())
    assert waits == [60, 60]
    assert cloud.status()["counts"] == {"queued": 1}
    assert not cloud.due()


def test_policy_change_still_allows_safe_removal(rig, monkeypatch):
    book, _db, _now, *_ = rig
    act = book.propose("定时 每天 08:00 整理行业消息")
    apply(book, act)
    monkeypatch.setattr("gateway.schedules.requires_confirmation", lambda _: True)
    assert "行业" not in book.propose("定时列表")
    removal = book.propose("取消定时 " + act["id"])
    assert "行业" not in book.describe(removal)
    assert "已取消" in book.apply(removal)
    assert not book.count()


def test_legacy_private_schedule_is_hidden_not_sent_and_can_be_cancelled(rig):
    book, db, now, *_ = rig
    act = book.propose("定时 每天 08:00 提醒我休息")
    apply(book, act)
    with db.db:
        saved = db.get(KEY)
        saved["tasks"][act["id"]]["text"] = "提醒我 device_code=example"
        db.put(KEY, saved)
    listing = book.propose("定时列表")
    assert "内容已隐藏" in listing and "example" not in listing
    now[0] = act["due"]
    enqueue = new_job(db)
    assert not book.tick(enqueue, allow_queries=False)
    enqueue.assert_not_called()
    assert "权限限制" in book.propose("定时列表")
    removal = book.propose("取消定时 " + act["id"])
    assert "example" not in book.describe(removal)
    assert "已取消" in book.apply(removal)
    assert not db.get(KEY)["tasks"]
