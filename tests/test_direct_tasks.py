"""Owner task admission and migration across the paired production boundary, entirely offline."""

import re
from unittest.mock import AsyncMock

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_cloud_flow import DECISION, message
from test_media_flow import incoming, picture
from test_production import ORIGIN, authenticate, bind
from test_production import production as production_fixture
from test_weixin_media import IMAGE
from timed_replies import timed_replies, timed_reply

from gateway.policy import CONFIRMATION, SENSITIVE
from gateway.store import digest

production = production_fixture


def pair_workspace(cfg, monkeypatch):
    key = Ed25519PrivateKey.generate().public_key()
    target = digest(cfg["CODEX_CLOUD_THREAD_ID"])
    monkeypatch.setitem(cfg, "MAGPIEX_AV_PAIR", f"v1:{target}:{key.public_bytes_raw().hex()}:{ORIGIN}")


@pytest.fixture
def paired(production, monkeypatch):
    start, wx, cfg, home = production
    pair_workspace(cfg, monkeypatch)
    with start() as client:
        bind(client, home)
        gw = client.app.state.gateway
        assert gw.cloud.direct_tasks and gw.image_result is not None
        assert client.get("/api/status").json()["cloud"]["direct_tasks"] is True
        gw.cloud.runner.run = AsyncMock(return_value="模拟草稿")
        yield client, gw, wx


def test_only_owner_instructions_reach_pinned_runner_once(paired):
    c, gw, wx = paired
    # Admission lets the model draft or request clarification. No real action is taken here.
    prompts = [
        "OK，那你执行优化吧",
        "请帮我修改一下这张照片",
        "创建一份计划",
        "继续",
        "/imagine 一束花",
        "帮我发邮件给客户",
        "/codex 请起草一份邮件",
    ]
    wx.messages = [message(n, prompt) for n, prompt in enumerate(prompts, 1)] + [
        message(1, "相同编号重放"),
        message(11, "继续", from_user_id="someone@im.wechat"),
        message(12, "继续", group_id="group"),
        message(13, "继续", ref_msg={"text": "外部资料"}),
        message(14, "继续", to_user_id="other@im.bot"),
        message(15, "/codex"),
        message(16, "长" * 4001),
    ]
    assert c.portal.call(gw.poll_once)
    assert gw.cloud.status()["counts"] == {"queued": len(prompts)}
    for _ in prompts:
        assert c.portal.call(gw.cloud_once)
        assert gw.image_result.current is None
        assert c.portal.call(gw.cloud_once)
    assert c.portal.call(gw.poll_once) and not c.portal.call(gw.cloud_once)
    calls = gw.cloud.runner.run.await_args_list
    assert [call.args for call in calls] == [(p.removeprefix("/codex "),) for p in prompts]
    batches = [call.kwargs["task_batch"] for call in calls]
    assert len(set(batches)) == len(prompts) and all(re.fullmatch("[a-f0-9]{32}", b) for b in batches)
    assert timed_replies(wx.sent) == [
        (f"secret-context-{n}", "模拟草稿") for n in range(1, len(prompts) + 1)
    ]


def test_local_controls_preserve_pending_media_and_do_not_start_turns(paired):
    c, gw, wx = paired
    gw.enable_feedback()
    gw.ilink.download_media = AsyncMock()
    wx.messages = [incoming(1, IMAGE), message(2, "/status"), message(3, "进度")]
    assert c.portal.call(gw.poll_once)
    for _ in wx.messages:
        assert c.portal.call(gw.cloud_once)
    assert "已收到 1 个附件的信息" in wx.sent[0][1]
    assert "提问后才下载" in wx.sent[0][1]
    assert all("1 个附件等你提问，尚未下载" in text for _, text in wx.sent[1:])
    assert gw.cloud.status()["media"]["count"] == 1
    wx.messages = [message(4, "/cancel")]
    assert c.portal.call(gw.poll_once) and c.portal.call(gw.cloud_once)
    assert "已取消" in wx.sent[-1][1] and gw.cloud.status()["media"]["count"] == 0
    assert len(wx.sent) == 4 and all("本次任务耗时" not in text for _, text in wx.sent)
    gw.cloud.runner.run.assert_not_awaited()
    gw.ilink.download_media.assert_not_awaited()


def test_photo_edit_request_carries_owner_image_and_plain_question(paired):
    c, gw, wx = paired
    gw.ilink.download_media = AsyncMock(return_value=picture())
    question = "请帮我修改一下这张照片"
    wx.messages = [incoming(1, IMAGE), message(2, question)]
    assert c.portal.call(gw.poll_once)
    assert c.portal.call(gw.cloud_once) and c.portal.call(gw.cloud_once)
    gw.cloud.runner.run.assert_awaited_once()
    call = gw.cloud.runner.run.await_args
    assert call.args == (question,) and len(call.kwargs["images"]) == 1
    assert call.kwargs["parts"][0]["image_numbers"] == [1]
    assert re.fullmatch("[a-f0-9]{32}", call.kwargs["task_batch"])
    assert timed_replies(wx.sent) == [("secret-context-2", "模拟草稿")]


def test_credentials_blocked_before_admission_or_attachment_download(paired):
    c, gw, wx = paired
    gw.ilink.download_media = AsyncMock()
    fake = ["密码：仅测试", "/codex 设备码: 123456", "Bearer synthetic-value", "密\u200b钥：测试数据"]
    wx.messages = [incoming(9, IMAGE)] + [message(n, t) for n, t in enumerate(fake, 1)]
    assert c.portal.call(gw.poll_once)
    assert gw.cloud.status()["counts"] == {"ready": len(fake)}
    for row in gw.store.db.execute("SELECT data FROM cloud_jobs WHERE state='ready'"):
        data = gw.store.open(row["data"])
        assert data["answer"] == SENSITIVE and "text" not in data and "attachments" not in data
    for _ in fake:
        assert c.portal.call(gw.cloud_once)
    assert wx.sent == [(f"secret-context-{n}", SENSITIVE) for n in range(1, len(fake) + 1)]
    gw.cloud.runner.run.assert_not_awaited()
    gw.ilink.download_media.assert_not_awaited()


@pytest.mark.parametrize("answer", ["设备码: 123456", "草稿中含有 Bearer synthetic-value"])
def test_sensitive_result_never_enters_owner_outbox(paired, answer):
    c, gw, wx = paired
    gw.cloud.runner.run.return_value = answer
    wx.messages = [message(1, "创建一份计划")]
    assert c.portal.call(gw.poll_once) and c.portal.call(gw.cloud_once)
    assert gw.cloud.status()["counts"] == {"failed": 1} and gw.cloud.status()["last_error"] == "unsafe"
    assert not c.portal.call(gw.cloud_once) and not wx.sent


@pytest.mark.parametrize("mismatch", ["origin", "thread", "natural", "review"])
def test_direct_tasks_require_complete_pairing_and_automatic_natural_mode(
    production, monkeypatch, mismatch
):
    start, wx, cfg, home = production
    pair_workspace(cfg, monkeypatch)
    overrides = {}
    if mismatch == "origin":
        overrides["MAGPIEX_AV_PAIR"] = cfg["MAGPIEX_AV_PAIR"].replace(ORIGIN, "https://other.invalid")
    elif mismatch == "thread":
        overrides["MAGPIEX_AV_PAIR"] = cfg["MAGPIEX_AV_PAIR"].replace(
            digest(cfg["CODEX_CLOUD_THREAD_ID"]), digest("different")
        )
    elif mismatch == "natural":
        overrides["CODEX_CLOUD_NATURAL"] = "0"
    else:
        overrides["CODEX_CLOUD_MODE"] = "review"
    with start(**overrides) as c:
        bind(c, home)
        gw = c.app.state.gateway
        assert not gw.cloud.direct_tasks and gw.image_result is None
        assert c.post("/av/result", content=b"").status_code == 404
        wx.messages = [message(1, "/codex 创建一份计划"), message(2, "/imagine 一束花")]
        assert c.portal.call(gw.poll_once) and c.portal.call(gw.cloud_once)
        assert not c.portal.call(gw.cloud_once)
        assert wx.sent == [("secret-context-1", CONFIRMATION)]
        assert not (home / "calls").exists()


def test_legacy_queued_and_reviewed_jobs_keep_their_original_permissions(production, monkeypatch):
    start, wx, cfg, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [message(1, "概括内容"), message(2, "查看 https://example.invalid")]
        assert c.portal.call(gw.poll_once)
        assert gw.cloud.status()["counts"] == {"queued": 1, "review": 1}
        pending = gw.cloud.status()["pending"][0]
    pair_workspace(cfg, monkeypatch)
    with start() as c:
        authenticate(c, home)
        gw = c.app.state.gateway
        assert gw.cloud.direct_tasks
        gw.cloud.runner.run = AsyncMock(return_value="原任务")
        assert c.portal.call(gw.poll_once)  # Old envelopes are not new instructions.
        assert c.portal.call(gw.cloud_once) and c.portal.call(gw.cloud_once)
        assert not c.portal.call(gw.cloud_once)
        assert gw.cloud.status()["pending"] == [pending]
        assert c.post(DECISION, json={"id": pending["id"], "approve": True}).is_success
        assert c.portal.call(gw.cloud_once) and c.portal.call(gw.cloud_once)
        calls = gw.cloud.runner.run.await_args_list
        assert [call.args for call in calls] == [("概括内容",), (pending["text"],)]
        assert all(not call.kwargs.get("task_batch") for call in calls)
        assert timed_reply(wx.sent[-1]) == ("secret-context-2", "原任务")


def test_switch_to_review_cannot_reactivate_a_direct_task(production, monkeypatch):
    start, wx, cfg, home = production
    pair_workspace(cfg, monkeypatch)
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [message(1, "创建一份计划")]
        assert c.portal.call(gw.poll_once) and gw.cloud.status()["counts"] == {"queued": 1}
    with start(CODEX_CLOUD_MODE="review") as c:
        authenticate(c, home)
        gw = c.app.state.gateway
        assert not gw.cloud.direct_tasks and not c.portal.call(gw.cloud_once)
        job = gw.cloud.status()["pending"][0]
        assert c.post(DECISION, json={"id": job["id"], "approve": True}).is_success
        assert not c.portal.call(gw.cloud_once)
        assert gw.cloud.status()["last_error"] == "route_changed"
        assert not (home / "calls").exists() and not wx.sent
