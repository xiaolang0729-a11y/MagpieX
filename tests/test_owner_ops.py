"""End-to-end controls through iLink and the production queue, with no real recipients."""

import re
from datetime import datetime, timedelta, timezone

import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired_fixture
from test_direct_tasks import production as production_fixture
from test_media_flow import incoming
from test_weixin_media import IMAGE

from gateway import store

paired = paired_fixture
production = production_fixture


@pytest.fixture
def clock(monkeypatch):
    stamp = [store.now()]
    monkeypatch.setattr(store, "now", lambda: stamp[0])
    return stamp


def poll(pair, *messages):
    c, gw, wx = pair
    wx.messages = list(messages)
    assert c.portal.call(gw.poll_once)


def ask(pair, n, text, **wire):
    c, gw, wx = pair
    poll(pair, message(n, text, **wire))
    assert c.portal.call(gw.cloud_once, "send")
    assert wx.sent[-1][0] == f"secret-context-{n}"
    return wx.sent[-1][1]


def approve(card):
    assert "尚未执行" in card and "北京时间" in card
    return re.search(r"批准 [0-9A-F]{10}", card)[0]


def test_card_requires_standalone_owner_text_once(paired):
    c, gw, _wx = paired
    card = ask(paired, 1, "定时 10分钟后 提醒我喝水")
    command = approve(card)
    assert not gw.cloud.controls.book.count() and not gw.store.get("push_route")
    status = c.get("/api/status").json()
    assert command.split()[1] not in str(status) and "喝水" not in str(status)
    assert status["cloud"]["operations"]["approval_until"] > store.now()
    poll(
        paired,
        message(2, command, from_user_id="other"),
        message(3, command, group_id="other"),
        message(4, command, ref_msg={"text": "quote"}),
    )
    assert not c.portal.call(gw.cloud_once)
    assert ask(paired, 5, "同意") == card
    assert "单独" in ask(paired, 6, "/codex " + command)
    assert "单独" in ask(paired, 7, command + " 并且转发")
    voice = {"type": 3, "voice_item": {"text": command}}
    assert "不能授权" in ask(paired, 8, "", item_list=[voice])
    assert "不能授权" in ask(
        paired, 9, command, item_list=[IMAGE, {"type": 1, "text_item": {"text": command}}]
    )
    assert "不匹配" in ask(paired, 10, "批准 " + ("A" if command[3] != "A" else "B") + command[4:])
    assert ask(paired, 11, "待确认") == card
    assert not gw.cloud.controls.book.count()
    assert "已创建" in ask(paired, 12, command)
    poll(paired, message(12, command))
    assert not c.portal.call(gw.cloud_once)
    assert "已处理" in ask(paired, 13, command)
    assert gw.cloud.controls.summary() == {"active": 1, "approval_until": 0}
    gw.cloud.runner.run.assert_not_awaited()


def test_reject_replacement_expiration_and_stale_outbox(paired, clock):
    c, gw, _wx = paired
    cmd = approve(ask(paired, 1, "定时 每天 08:30 汇总行业新闻"))
    newer = approve(ask(paired, 2, "定时 每周一 09:00 整理上周工作"))
    assert "不匹配" in ask(paired, 3, cmd)
    assert "已拒绝" in ask(paired, 4, newer.replace("批准", "拒绝"))
    assert "已处理" in ask(paired, 5, newer)
    poll(paired, message(6, "定时 明天 09:00 提醒我开会"))
    late = gw.store.get("owner_approval")["code"]
    clock[0] += 300
    assert not c.portal.call(gw.cloud_once)
    assert "已过期" in ask(paired, 7, "批准 " + late)
    assert not gw.cloud.due() and not gw.store.get("owner_approval")
    assert not gw.cloud.controls.book.count() and not gw.store.get("push_route")
    assert "只读" in ask(paired, 8, "定时 每天 08:30 给客户发送通知")
    gw.cloud.runner.run.assert_not_awaited()


def test_renew_or_disconnect_drops_approvals(paired):
    _c, gw, _wx = paired
    cmd = approve(ask(paired, 1, "定时 10分钟后 提醒我运动"))
    gw.store.renew(gw.store.get("account"))
    assert "不匹配" in ask(paired, 2, cmd)
    ask(paired, 3, "定时 10分钟后 提醒我运动")
    gw.expire_wechat()
    assert not gw.store.get("owner_approval")


def test_short_reminder_approval_ends_at_its_due_time(paired, clock):
    _, gw, _ = paired
    card = ask(paired, 1, "定时 1分钟后 提醒我休息")
    cmd = approve(card)
    due = clock[0] + 60
    assert gw.cloud.controls.summary()["approval_until"] == due
    assert datetime.fromtimestamp(due, timezone(timedelta(hours=8))).strftime("%H:%M:%S 前") in card
    clock[0] = due
    assert "没有待确认" in ask(paired, 2, "待确认")
    assert "已过期" in ask(paired, 3, cmd)
    assert not gw.cloud.controls.book.count()


def test_short_reminder_resume_deadline_and_legacy_card(paired, clock):
    _, gw, _ = paired
    first = ask(paired, 1, "定时 10分钟后 提醒我喝水")
    assert gw.cloud.controls.summary()["approval_until"] == clock[0] + 300
    created = ask(paired, 2, approve(first))
    sid = re.search(r"S[0-9A-F]{6}", created)[0]
    assert "已暂停" in ask(paired, 4, approve(ask(paired, 3, "暂停定时 " + sid)))
    clock[0] += 570
    card = ask(paired, 5, "恢复定时 " + sid)
    assert gw.cloud.controls.summary()["approval_until"] == clock[0] + 30
    # A pre-upgrade card can still have the original five-minute TTL on disk.
    with gw.store.db:
        record = gw.store.get("owner_approval")
        gw.store.put("owner_approval", {**record, "until": clock[0] + 300})
    clock[0] += 30
    assert not gw.cloud.controls.summary()["approval_until"]
    assert "已过期" in ask(paired, 6, approve(card))
    assert not gw.cloud.controls.book.count()


@pytest.mark.parametrize("text", ["提醒我喝水", "整理上周工作"])
def test_once_live_context_and_read_only_query(paired, clock, text):
    c, gw, wx = paired
    cmd = approve(ask(paired, 1, "定时 1分钟后 " + text))
    reply = ask(paired, 2, cmd)
    sid = re.search(r"S[0-9A-F]{6}", reply)[0]
    clock[0] += 60
    assert len(gw.cloud.due()) == 1 and not gw.cloud.due()
    assert not gw.cloud.controls.book.count()
    gw.store.renew(gw.store.get("account"))
    assert gw.store.get("push_route")
    if text.startswith("提醒我"):
        assert not c.portal.call(gw.cloud_once, "run")
        gw.cloud.runner.run.assert_not_awaited()
    else:
        assert c.portal.call(gw.cloud_once, "run")
        gw.cloud.runner.run.assert_awaited_once_with(text, scheduled=True)
    poll(paired, message(3, "定时列表"))
    assert c.portal.call(gw.cloud_once, "send")
    assert wx.sent[-1][0] == "secret-context-3" and sid in wx.sent[-1][1]
    assert ("喝水" if text.startswith("提醒我") else "模拟草稿") in wx.sent[-1][1]
    assert not gw.store.get("push_route")
    assert c.portal.call(gw.cloud_once, "send") and not c.portal.call(gw.cloud_once)


def test_old_clear_never_drops_a_different_job(paired):
    c, gw, _wx = paired
    poll(paired, message(1, "写一段文案"), message(2, "检查拼写"))
    prompt = ask(paired, 3, "清空排队")
    assert "写一段文案" in prompt and "检查拼写" in prompt
    poll(paired, message(4, "新任务"))
    assert "已变化" in ask(paired, 5, approve(prompt))
    jobs = ask(paired, 6, "排队列表")
    tag = re.search(r"Q[0-9A-F]{8}", jobs)[0]
    decision = approve(ask(paired, 7, "取消排队 " + tag))
    assert "已取消 1" in ask(paired, 8, decision)
    assert "写一段文案" not in ask(paired, 9, "排队列表")
    decision = approve(ask(paired, 10, "清空排队"))
    assert "已取消 2" in ask(paired, 11, decision)
    assert "没有可取消" in ask(paired, 12, "排队列表")
    assert not c.portal.call(gw.cloud_once)
    gw.cloud.runner.run.assert_not_awaited()


def test_controls_leave_pending_photos_untouched(paired):
    c, gw, _wx = paired
    poll(paired, incoming(1, IMAGE))
    assert c.portal.call(gw.cloud_once)
    previous = gw.store.get("pending_media")
    cmd = approve(ask(paired, 2, "定时 每天 08:30 汇总行业新闻"))
    sid = re.search(r"S[0-9A-F]{6}", ask(paired, 3, cmd))[0]
    for n, op in enumerate(["暂停", "恢复", "取消"], 2):
        decision = approve(ask(paired, n * 2, op + "定时 " + sid))
        assert "已" + op in ask(paired, n * 2 + 1, decision)
        assert bool(gw.store.get("push_route")) == (op == "恢复")
    assert previous and gw.store.get("pending_media") == previous
    gw.cloud.runner.run.assert_not_awaited()
