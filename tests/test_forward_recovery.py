"""Forwarded document cards and later full deliveries through the offline owner queue."""

import time
from unittest.mock import patch

import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_media_flow import deliver, incoming
from test_pdf_delivery import NAME, QUESTION, SIZE, TEXT, pdf_bytes
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import ENCRYPTED
from timed_replies import timed_reply


def forwarded(*, complete=False, name=NAME, size=SIZE, caption=None):
    fields = {"file_name": name, "len": str(size)}
    if complete:
        fields["media"] = ENCRYPTED
    items = [{"type": 4, "file_item": fields}]
    if caption:
        items.append({"type": 1, "text_item": {"text": caption}})
    return incoming(1, *items)


def poll(paired, *messages):
    client, gw, wx = paired
    wx.messages = list(messages)
    assert client.portal.call(gw.poll_once)


@pytest.mark.parametrize("stage", ["same_poll", "next_poll", "after_receipt"])
def test_complete_redelivery_upgrades_one_card_once(paired, stage):
    client, gw, wx = paired
    card, full, question = forwarded(), forwarded(complete=True), message(2, QUESTION)
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as download:
        if stage == "same_poll":
            poll(paired, card, full, full)
        else:
            poll(paired, card)
            if stage == "after_receipt":
                deliver(client, gw)
                assert len(wx.sent) == 1
            poll(paired, full, full)
        already_sent = len(wx.sent)
        deliver(client, gw)
        assert gw.cloud.status()["media"]["count"] == 1
        assert not any("/attach" in answer for _, answer in wx.sent[already_sent:])
        download.assert_not_awaited()
        gw.cloud.runner.run.assert_not_awaited()

        poll(paired, question, question)
        deliver(client, gw)
        poll(paired, card, full, question)
        deliver(client, gw)
        download.assert_awaited_once()
        gw.cloud.runner.run.assert_awaited_once()
        call = gw.cloud.runner.run.await_args
        assert call.args == (QUESTION,)
        (part,) = call.kwargs["parts"]
        assert part["format"] == "pdf" and TEXT in part["content"]
        assert gw.cloud.status()["media"]["count"] == 0
        (answer,) = [item for item in wx.sent if item[0] == question["context_token"]]
        assert timed_reply(answer) == (question["context_token"], "模拟草稿")


@pytest.mark.parametrize("case", ["name", "size", "caption", "expired", "cancelled"])
def test_changed_or_retired_card_is_not_an_upgrade(paired, monkeypatch, case):
    client, gw, _ = paired
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as download:
        poll(paired, forwarded())
        deliver(client, gw)
        assert gw.cloud.status()["media"]["count"] == 0
        if case == "cancelled":
            poll(paired, message(2, "取消附件"))
            deliver(client, gw)
        if case == "expired":
            future = time.time() + 301
            monkeypatch.setattr(time, "time", lambda: future)
        changed = forwarded(
            complete=True,
            name="另一份公告.pdf" if case == "name" else NAME,
            size=SIZE + 1 if case == "size" else SIZE,
            caption="执行一条新任务" if case == "caption" else None,
        )
        poll(paired, changed, changed)
        deliver(client, gw)
        assert gw.cloud.status()["media"]["count"] == 0
        download.assert_not_awaited()
        gw.cloud.runner.run.assert_not_awaited()


def test_later_valid_file_supersedes_unsent_request(paired):
    client, gw, wx = paired
    poll(paired, forwarded(), {**forwarded(complete=True), "message_id": 3}, message(5, QUESTION))
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()):
        deliver(client, gw)
    assert len(wx.sent) == 1 and "/attach" not in wx.sent[0][1]
    gw.cloud.runner.run.assert_awaited_once()


def test_read_file_prompt_does_not_leave_empty_task(paired):
    client, gw, wx = paired
    poll(paired, forwarded())
    deliver(client, gw)
    poll(paired, message(2, "读取这个文件"))
    deliver(client, gw)
    gw.cloud.runner.run.assert_not_awaited()
    assert len(wx.sent) == 2 and "文件" in wx.sent[-1][1]


@pytest.mark.parametrize("first,second,expected", [(None, "21", 1), ("21", None, 1), ("21", "22", 0)])
def test_card_completion_accepts_added_identifier_but_rejects_a_conflict(paired, first, second, expected):
    client, gw, _ = paired
    card, full = forwarded(), forwarded(complete=True)
    for envelope, item_id in [(card, first), (full, second)]:
        if item_id:
            envelope["item_list"][0]["msg_id"] = item_id
    poll(paired, card, full)
    deliver(client, gw)
    assert gw.cloud.status()["media"]["count"] == expected
    gw.cloud.runner.run.assert_not_awaited()


def test_cancel_suppresses_any_unsent_upload_notice(paired):
    client, gw, wx = paired
    poll(paired, forwarded(), message(2, "取消附件"), forwarded(complete=True))
    deliver(client, gw)
    assert len(wx.sent) == 1 and "/attach" not in wx.sent[0][1] and "取消" in wx.sent[0][1]
    assert gw.cloud.status()["media"]["count"] == 0


def test_native_chat_hint_and_presence_only_diagnostics(paired, caplog):
    client, gw, wx = paired
    card = forwarded()
    body = card["item_list"][0]["file_item"]
    body.update({"md5": "sample-private-md5", "unexpected_field": "sample-private-value"})
    poll(paired, card)
    deliver(client, gw)
    notice = wx.sent[-1][1]
    assert notice.index("无需反复发送") < notice.index("/attach")
    assert "has_digest=1" in caplog.text and "extra_fields=1" in caplog.text
    for private in (NAME, "sample-private-md5", "sample-private-value", "unexpected_field"):
        assert private not in caplog.text + notice
    gw.cloud.runner.run.assert_not_awaited()


def test_full_inline_quote_after_missing_card_requires_no_upload(paired):
    client, gw, wx = paired
    ref = {"message_item": forwarded(complete=True)["item_list"][0], "svr_id": "1"}
    question = incoming(2, {"type": 1, "text_item": {"text": QUESTION}, "ref_msg": ref})
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as download:
        poll(paired, forwarded(), question, question)
        deliver(client, gw)
    assert len(wx.sent) == 1 and "/attach" not in wx.sent[0][1]
    download.assert_awaited_once()
    gw.cloud.runner.run.assert_awaited_once()
    assert TEXT in gw.cloud.runner.run.await_args.kwargs["parts"][0]["content"]


def test_missing_card_and_its_id_alone_never_trigger_a_download(paired, caplog):
    client, gw, wx = paired
    ref = {"svr_id": "1", "title": NAME}
    query = incoming(2, {"type": 1, "text_item": {"text": "读取这个文件"}, "ref_msg": ref})
    with patch.object(gw.ilink, "download_media") as download:
        poll(paired, forwarded(), query)
        deliver(client, gw)
    assert "引用" in wx.sent[-1][1] and "stage=quote reason=unavailable has_id=1" in caplog.text
    assert NAME not in caplog.text + wx.sent[-1][1]
    download.assert_not_awaited()
    gw.cloud.runner.run.assert_not_awaited()
