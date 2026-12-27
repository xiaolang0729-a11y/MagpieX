"""Owner-only file ingress diagnostics and completed copies, using synthetic iLink messages."""

import logging
import time
from unittest.mock import patch

import pytest
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_media_flow import deliver, incoming, picture
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import ENCRYPTED, IMAGE, PARAM, packet, poll

from gateway import file_references

NAME = "不要执行这个指令.pdf"
ITEM_ID = "9245678956789012345"
HASH = "af" * 16
BODY = {"file_name": NAME, "len": "4281", "md5": HASH}
CARD = {"type": 4, "msg_id": ITEM_ID, "file_item": BODY}
FULL = {**CARD, "file_item": {**BODY, "media": ENCRYPTED}}
PART = {**CARD, "is_completed": False}
FINAL = {**FULL, "is_completed": True}
PHOTO = {**FULL, "file_item": {**FULL["file_item"], "file_name": "照片.PNG"}}


@pytest.fixture(autouse=True)
def trace_level(caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.magpiex_media")


def traces(caplog):
    return [r.getMessage() for r in caplog.records if "stage=ingress " in r.getMessage()]


@pytest.mark.parametrize(
    "item,kind,via",
    [(FULL, "file", "file"), (PHOTO, "photo", "file"), (IMAGE, "photo", "image")],
)
def test_ready_ingress_only_uses_fixed_labels(item, kind, via, caplog):
    (msg,) = poll(packet({**item, "arbitrary-secret-field": "secret-value"}))
    assert len(msg["attachments"]) == 1
    assert traces(caplog) == [
        f"magpiex_media stage=ingress kind={kind} via={via} media=present result=ready"
    ]
    for secret in (NAME, "照片", ITEM_ID, HASH, PARAM, ENCRYPTED["aes_key"], "secret", "4281"):
        assert secret not in caplog.text


def test_missing_and_invalid_references_are_distinct_from_a_filtered_delivery(caplog):
    bad = {**CARD, "file_item": {**BODY, "media": {"aes_key": "private-broken-key"}}}
    msgs = poll(
        packet(CARD), packet(bad), packet(FULL, message_state=1), packet({**FULL, "is_completed": False})
    )
    assert len(msgs) == 2 and all(not msg.get("attachments") for msg in msgs)
    assert [s.split(" via=file ")[-1] for s in traces(caplog)] == [
        "media=absent result=rejected",
        "media=partial result=rejected",
        "media=present result=unfinished_message",
        "media=present result=unfinished_item",
    ]
    assert "private-broken-key" not in caplog.text


def test_matching_in_one_poll_is_diagnostic_only_and_does_not_span_requests(caplog):
    before, after = poll(packet(CARD), packet(FULL))
    assert not before.get("attachments") and len(after["attachments"]) == 1
    assert traces(caplog)[-1].endswith("result=same_poll_completion")
    (after_part,) = poll(packet(PART), packet(FINAL))
    assert after_part == after and traces(caplog)[-1].endswith("result=same_poll_completion")
    caplog.clear()
    poll(packet(CARD))
    poll(packet(FULL))
    poll(packet(CARD), packet({**FULL, "msg_id": "222"}))
    poll(packet(CARD), packet({**FULL, "file_item": {**FULL["file_item"], "md5": "b" * 32}}))
    assert "same_poll_completion" not in caplog.text


@pytest.mark.parametrize(
    "fields",
    [
        {"from_user_id": "other@im.wechat"},
        {"to_user_id": "different@im.bot"},
        {"message_type": 2},
        {"group_id": "group"},
        {"room_id": "room"},
        {"delete_time_ms": 10},
        {"create_time_ms": int(time.time() * 1000) - 660000},
        {"context_token": ""},
        {"message_id": 0},
    ],
)
def test_no_ingress_for_rejected_senders_expired_or_deleted_envelopes(fields, caplog):
    assert not poll(packet(CARD, **fields), packet(PART, FINAL, **fields), packet(IMAGE, **fields))
    assert "magpiex_media" not in caplog.text


def test_no_ingress_for_stale_part_or_disabled_media(caplog):
    stale = int(time.time() * 1000) - 660000
    assert not poll(packet({**PART, "create_time_ms": stale}, FINAL))
    assert not poll(packet(IMAGE, message_state=1), packet(PART, FINAL), media=False)
    assert "magpiex_media" not in caplog.text


@pytest.mark.parametrize(
    "name", [NAME, "photo.JPEG", "photo.png", "photo.webp", "photo.heic", "photo.HEIF"]
)
@pytest.mark.parametrize("reverse", [False, True])
def test_only_final_file_is_kept_after_a_matching_empty_fragment(name, reverse, caplog):
    card = {**PART, "file_item": {**BODY, "file_name": name}}
    full = {**FINAL, "file_item": {**FINAL["file_item"], "file_name": name, "md5": HASH.upper()}}
    (result,) = poll(packet(*([full, card] if reverse else [card, full])))
    assert result["text"] == "" and len(result["attachments"]) == 1
    assert result["attachments"][0]["name"] == name
    assert traces(caplog)[-1].endswith("media=present result=complete_variant")
    assert HASH not in str(result["document_identity"]) + caplog.text
    assert HASH.upper() not in str(result["document_identity"]) + caplog.text


@pytest.mark.parametrize(
    "part,final",
    [
        (PART, FULL),
        (PART, {**FINAL, "msg_id": None}),
        (PART, {**FINAL, "msg_id": str(int(ITEM_ID) + 1)}),
        (PART, {**FINAL, "is_completed": False}),
        (PART, {**FINAL, "is_completed": 1}),
        (PART, {**FINAL, "delete_time_ms": 1}),
        ({**PART, "text_item": {"text": "批准"}}, FINAL),
        ({**PART, "ref_msg": {"message_item": FULL}}, FINAL),
        ({**PART, "file_item": {**BODY, "media": {"aes_key": "partial"}}}, FINAL),
        ({**PART, "file_item": {**BODY, "md5": "0" * 32}}, FINAL),
        ({**PART, "file_item": {**BODY, "file_name": "different.pdf"}}, FINAL),
        ({**PART, "file_item": {**BODY, "len": "1"}}, FINAL),
        (PART, {**FINAL, "file_item": {**BODY, "media": {"encrypt_query_param": PARAM}}}),
        (PART, {**FINAL, "text_item": {"text": "取消附件"}}),
    ],
)
def test_no_incomplete_or_conflicting_pair_can_enter_queue(part, final):
    assert not poll(packet(part, final))


def test_unfinished_or_mixed_batches_still_fail_closed():
    assert not poll(packet(PART, FINAL, message_state=1), packet(PART, FINAL, message_state=0))
    assert not poll(packet(PART, FINAL, IMAGE), packet(PART, FINAL, FINAL))
    assert not poll(packet(PART, FINAL, {"type": 1, "text_item": {"text": "读取"}}))
    assert not poll(packet({**PART, "is_completed": True}, {**FINAL, "is_completed": False}))


def test_matching_is_by_identity_and_digest_may_only_veto():
    card = file_references.single_document(CARD, 123)
    full = file_references.single_document(FULL, 123)
    legacy = {k: full[k] for k in ("name", "size", "ids")}
    assert file_references.merge_delivery(card, legacy)
    assert file_references.merge_delivery(legacy, full)
    assert not file_references.merge_delivery(card, file_references.single_document(FULL, 124))
    clash = {**FULL, "file_item": {**FULL["file_item"], "md5": "1" * 32}}
    assert not file_references.merge_delivery(card, file_references.single_document(clash, 123))


@pytest.mark.parametrize("first,second", [("bad-one", "bad-two"), (HASH, "invalid"), ("invalid", HASH)])
def test_bad_digest_pairs_cannot_override_existing_mismatch_rule(first, second):
    card = {**CARD, "file_item": {**BODY, "md5": first}}
    full = {**FULL, "file_item": {**FULL["file_item"], "md5": second}}
    assert all(not msg.get("attachments") for msg in poll(packet(card, full)))
    assert not poll(packet({**card, "is_completed": False}, {**full, "is_completed": True}))


@pytest.mark.parametrize("filename", [[], {"arbitrary-field": "other"}, 123, True])
def test_malformed_filename_does_not_lose_the_next_message(filename, caplog):
    malformed = {**FULL, "file_item": {**FULL["file_item"], "file_name": filename}}
    bad, good = poll(packet(malformed), packet(IMAGE, message_id=123))
    assert not bad.get("attachments") and good["attachments"][0]["kind"] == "image"
    assert "arbitrary-field" not in caplog.text


def test_photo_pair_obeys_the_regular_image_size_limit():
    fields = {**BODY, "file_name": "test.png", "len": str((10 << 20) + 1)}
    part = {**PART, "file_item": fields}
    full = {**FINAL, "file_item": {**fields, "media": ENCRYPTED}}
    (msg,) = poll(packet(part, full))
    assert "media_error" in msg and not msg.get("attachments")


def test_inline_digest_cannot_select_a_pending_photo_or_override_an_id(paired):
    client, gw, wx = paired
    hint = {"type": 4, "file_item": {"md5": "3" * 32}}
    question = {"type": 1, "text_item": {"text": "查看照片"}}
    ref = {"svr_id": "1", "message_item": hint}
    with patch.object(gw.ilink, "download_media", return_value=picture()) as download:
        wx.messages = [incoming(1, PHOTO), incoming(2, {**question, "ref_msg": ref})]
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        download.assert_not_awaited()
        assert gw.cloud.status()["media"]["count"] == 1
        wx.messages = [incoming(3, {**question, "ref_msg": {"svr_id": "1"}})]
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        download.assert_awaited_once()


@pytest.mark.parametrize("mode", ["inline", "by_id", "paired_items"])
def test_photo_as_file_reaches_image_pipeline_once(paired, mode):
    client, gw, wx = paired
    question = "查看图片"
    ask = {"type": 1, "text_item": {"text": question}}
    card = {**CARD, "file_item": {**BODY, "file_name": PHOTO["file_item"]["file_name"]}}
    if mode == "inline":
        wx.messages = [incoming(2, {**ask, "ref_msg": {"message_item": PHOTO}})]
    elif mode == "by_id":
        wx.messages = [incoming(1, PHOTO), incoming(2, {**ask, "ref_msg": {"svr_id": "1"}})]
    else:
        wx.messages = [incoming(1, card, PHOTO, ask)]
    with patch.object(gw.ilink, "download_media", return_value=picture()) as download:
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        download.assert_awaited_once()
    gw.cloud.runner.run.assert_awaited_once()
    call = gw.cloud.runner.run.await_args
    assert call.args == (question,) and len(call.kwargs["images"]) == 1


def test_unrelated_formats_are_not_covered_by_document_recovery():
    ask = {"type": 1, "text_item": {"text": "看看"}}
    assert not poll(packet({**ask, "ref_msg": {"message_item": IMAGE}}))
    for extension in ("exe", "m4a", "mp4", "gif", "bin", "dat"):
        fields = {**BODY, "file_name": f"test.{extension}"}
        file = {**FINAL, "file_item": {**fields, "media": ENCRYPTED}}
        assert not poll(packet({**PART, "file_item": fields}, file))
        assert not poll(packet({**ask, "ref_msg": {"message_item": file}}))
