"""Admission tests with an isolated owner, SQLite volume and synthetic iLink messages."""

import time
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from test_cloud_flow import BOT, OWNER, message
from test_weixin_media import IMAGE, SPOKEN, VOICE

from gateway import store
from gateway.cloud_queue import CloudQueue
from gateway.ilink import _personal_text
from gateway.policy import SENSITIVE
from gateway.store import StateError, Store
from gateway.weixin_media import VOICE_QUERY

ACCOUNT = {"user_id": OWNER, "bot_id": BOT}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    clock = [time.time_ns() // 1_000_000]
    monkeypatch.setattr(time, "time_ns", lambda: clock[0] * 1_000_000)
    monkeypatch.setattr(store, "now", lambda: clock[0] // 1000)
    path, key = tmp_path / "volume.db", Fernet.generate_key()
    connections = []

    def boot(*, thread="thread", mode="auto", natural=True, production=True):
        if connections:
            connections[-1].db.close()
        db = Store(path, key)
        connections.append(db)
        if not db.get("account"):
            db.bind(ACCOUNT)
        return CloudQueue(
            db, SimpleNamespace(thread_id=thread), mode, natural=natural, production=production
        )

    yield boot, clock
    if connections:
        connections[-1].db.close()


def receive(q, mid, stamp, text="修改代码", **fields):
    wire = message(mid, text, create_time_ms=stamp, **fields)
    msg = _personal_text(wire, OWNER, BOT, media=True, native_voice=True)
    return q.store.receive(ACCOUNT, str(mid), [msg] if msg else [], ["codex"], q)


def consume(q):
    row, data = q.claim(lane="run")
    q.result(row, data, answer="模拟结果")
    return data


def test_opt_in_only_new_bound_private_chat(rig):
    boot, now = rig
    q = boot()
    q.enable_direct()
    assert not q.owner_turns
    now[0] += 10
    receive(q, 1, now[0], "【微信】提交改动")
    now[0] += 100
    q = boot()
    q.enable_direct(owner_turns=True)
    assert q.owner_since_ms == now[0]
    now[0] += 100
    assert not receive(q, 1, now[0])  # Replayed message.
    assert not receive(q, 2, now[0], from_user_id="other")
    assert not receive(q, 3, now[0], group_id="group")
    assert not receive(q, 4, now[0], to_user_id="other")
    for i, stamp in enumerate([None, q.owner_since_ms - 2, q.owner_since_ms, now[0] + 60_001], 5):
        receive(q, i, stamp, "【微信】部署", owner_turn=True)
    for _ in range(5):
        data = consume(q)
        assert data["direct_task"] and "owner_turn" not in data
    for i, stamp in enumerate([now[0] - 20, now[0] + 60_000], 9):
        text = "  跑完测试之后提交。\n  保留换行\n"
        receive(q, i, stamp, text)
        data = consume(q)
        assert data["owner_turn"] is True and data["text"] == text
    assert q.claim(lane="run") is None


@pytest.mark.parametrize("mode", [{"production": False}, {"natural": False}, {"mode": "review"}])
def test_direct_owner_requires_production_auto_and_natural(rig, mode):
    boot, _ = rig
    q = boot(**mode)
    with pytest.raises(StateError):
        q.enable_direct(owner_turns=True)
    assert not q.owner_turns and not q.direct_tasks


def test_restart_resumes_same_grant_and_rebinding_drops_jobs(rig):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    since = q.owner_since_ms
    now[0] += 100
    receive(q, 1, now[0])
    q = boot()
    q.enable_direct(owner_turns=True)
    assert q.owner_since_ms == since and consume(q)["owner_turn"]
    receive(q, 2, now[0])
    now[0] += 10
    q = boot(thread="new-thread")
    q.enable_direct(owner_turns=True)
    assert q.owner_since_ms == now[0]
    assert not q.claim(lane="run")


@pytest.mark.parametrize("break_in", ["disabled", "unpaired", "older_release", "toggle"])
def test_privilege_does_not_survive_gap(rig, break_in):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    now[0] += 100
    receive(q, 1, now[0])
    delayed = now[0]
    if break_in == "older_release":
        # v0.3 writes its route record on every startup, ignoring new settings.
        with q.db:
            q.store.put("cloud_route", q.store.get("cloud_route"))
    elif break_in == "toggle":
        q.enable_direct(owner_turns=False)
    else:
        q = boot()
        if break_in == "disabled":
            q.enable_direct()
    now[0] += 100
    if break_in != "toggle":
        q = boot()
    q.enable_direct(owner_turns=True)
    assert q.owner_since_ms == now[0]
    receive(q, 2, delayed)
    receive(q, 3, now[0] + 1)
    assert [consume(q).get("owner_turn", False) for _ in range(3)] == [False, False, True]


def test_explicit_prefix_and_attachment_preserve_input(rig):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    now[0] += 10
    prompt = "  读取附图\n问题  "
    receive(q, 1, now[0], item_list=[IMAGE, {"type": 1, "text_item": {"text": prompt}}])
    receive(q, 2, now[0], item_list=[IMAGE])
    receive(q, 3, now[0], prompt)
    receive(q, 4, now[0], "/codex 帮我测试")
    for _ in range(2):
        data = consume(q)
        assert data["owner_turn"] and data["text"] == prompt and data["attachments"]
    assert consume(q)["text"] == "帮我测试"


def test_voice_and_local_controls_are_separate(rig):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    now[0] += 10
    receive(q, 1, now[0], item_list=[VOICE])
    receive(q, 2, now[0], item_list=[SPOKEN])
    voice = consume(q)
    assert voice["owner_turn"] and voice["text"] == VOICE_QUERY
    assert voice["attachments"][-1]["kind"] == "voice"
    spoken = consume(q)
    assert spoken["owner_turn"] and spoken["text"] == SPOKEN["voice_item"]["text"]


def test_help_sensitive_inputs_and_schedule(rig):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    now[0] += 5

    def local(mid, text):
        receive(q, mid, now[0], text)
        row, data = q.claim(lane="send")
        assert "owner_turn" not in data
        q.sent(row["id"], True)
        return data["answer"]

    assert "原会话" in local(1, "审批帮助")
    assert local(2, "密码：测试") == SENSITIVE
    assert "尚未执行" in local(3, "定时 1分钟后 汇总行业消息")
    assert "已创建" in local(4, "批准 " + q.store.get("owner_approval")["code"])
    now[0] += 60_000
    assert q.due()
    task = consume(q)
    assert task["schedule_id"] and "owner_turn" not in task and "direct_task" not in task


def test_exact_reply_validation_ignores_user_padding(rig):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    text = "  请只回复 123\n"
    for i, answer in enumerate(("456", "123"), 1):
        receive(q, i, now[0] + i, text)
        row, data = q.claim(lane="run")
        assert data["text"] == text
        q.result(row, data, answer=answer, jpeg=b"unused")
    assert q.status()["counts"] == {"failed": 1, "ready": 1}
    _, reply = q.claim(lane="send")
    assert reply["answer"] == "123" and "result_image" not in reply


def test_same_millisecond_reenable_cannot_restore_waiting_privileges(rig):
    boot, now = rig
    q = boot()
    q.enable_direct(owner_turns=True)
    receive(q, 1, now[0] + 1)
    q.enable_direct()
    q.enable_direct(owner_turns=True)
    assert q.owner_since_ms == now[0]
    receive(q, 2, now[0] + 1)
    assert "owner_turn" not in consume(q)
    assert consume(q)["owner_turn"] is True
