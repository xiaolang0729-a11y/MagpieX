"""Reproduce Tencent's item selection without accepting partial attachment batches."""

import time
from unittest.mock import patch

import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_media_flow import deliver, incoming
from test_pdf_delivery import NAME, QUESTION, SIZE, TEXT, pdf_bytes
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import ENCRYPTED, IMAGE, PARAM, packet, poll

CARD = {"type": 4, "file_item": {"file_name": NAME, "len": str(SIZE)}}
FULL = {"type": 4, "file_item": {**CARD["file_item"], "media": ENCRYPTED}}
ASK = {"type": 1, "text_item": {"text": QUESTION}}
QUOTE = {**ASK, "ref_msg": {"message_item": FULL, "title": "取消附件"}}


@pytest.mark.parametrize(
    "items,has_question",
    [
        ([CARD, FULL], False),
        ([FULL, CARD], False),
        ([CARD, QUOTE], True),
        ([QUOTE, CARD], True),
        ([CARD, FULL, ASK], True),
        ([{**CARD, "msg_id": "543"}, {**FULL, "msg_id": "543"}], False),
    ],
)
def test_only_complete_variant_is_processed_once(paired, items, has_question):
    client, gw, wx = paired
    msg = incoming(1, *items)
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as download:
        wx.messages = [msg, msg]
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        if not has_question:
            download.assert_not_awaited()
            assert gw.cloud.status()["media"]["count"] == 1
            wx.messages = [message(2, QUESTION)]
            assert client.portal.call(gw.poll_once)
            deliver(client, gw)
        download.assert_awaited_once()
    assert not any("/attach" in answer for _, answer in wx.sent)
    gw.cloud.runner.run.assert_awaited_once()
    call = gw.cloud.runner.run.await_args
    assert call.args == (QUESTION,)
    (part,) = call.kwargs["parts"]
    assert TEXT in part["content"]
    assert all(v not in str(call) for v in (PARAM, NAME, "取消附件"))


def variant(**fields):
    return {"type": 4, "file_item": {**CARD["file_item"], **fields}}


@pytest.mark.parametrize(
    "items",
    [
        (CARD, variant(file_name="other.pdf", media=ENCRYPTED)),
        (CARD, variant(len=str(SIZE + 1), media=ENCRYPTED)),
        (CARD, variant(len=None, media=ENCRYPTED)),
        (variant(md5="a" * 32), variant(md5="b" * 32, media=ENCRYPTED)),
        ({**CARD, "msg_id": "123"}, {**FULL, "msg_id": "456"}),
        ({**CARD, "msg_id": []}, FULL),
        ({**CARD, "text_item": {"text": "批准"}}, FULL),
        ({**CARD, "is_completed": False}, FULL),
        ({**CARD, "create_time_ms": int(time.time() * 1000) - 660000}, FULL),
        ({**CARD, "ref_msg": {"message_item": FULL}}, FULL),
        (CARD, FULL, IMAGE),
        (CARD, FULL, FULL),
        (CARD, FULL, ASK, ASK),
        (CARD, {**QUOTE, "ref_msg": {"message_item": variant(file_name="other.pdf", media=ENCRYPTED)}}),
        (variant(media={"full_url": "https://example.invalid"}), FULL),
        (CARD, variant(media={**ENCRYPTED, "encrypt_query_param": "bad param"})),
    ],
)
def test_conflicting_or_unrelated_variants_do_not_create_partial_tasks(items):
    assert all(not msg.get("attachments") for msg in poll(packet(*items)))


def test_multiple_regular_documents_remain_a_batch():
    (msg,) = poll(packet(FULL, FULL))
    assert len(msg["attachments"]) == 2


def test_card_diagnostics_describe_only_the_envelope_shape(caplog):
    for items, expected in [
        ((CARD,), "items=1 files=1 with_media=0 quoted_media=0"),
        (
            (CARD, variant(file_name="other.pdf", media=ENCRYPTED)),
            "items=2 files=2 with_media=1 quoted_media=0",
        ),
    ]:
        caplog.clear()
        poll(packet(*items))
        assert expected in caplog.text
        assert NAME not in caplog.text and PARAM not in caplog.text and "other.pdf" not in caplog.text


def test_rejection_of_mixed_quoted_file_is_visible_without_private_fields(caplog):
    poll(packet(variant(file_name="other.pdf"), QUOTE))
    assert "items=2 files=1 with_media=0 quoted_media=1" in caplog.text
    assert NAME not in caplog.text and PARAM not in caplog.text and "other.pdf" not in caplog.text


@pytest.mark.parametrize("svr_id", [[], "222", 111.0])
def test_mixed_quote_cannot_override_disagreeing_item_id(svr_id):
    question = {**QUOTE, "ref_msg": {**QUOTE["ref_msg"], "svr_id": svr_id}}
    assert not poll(packet({**CARD, "msg_id": "111"}, question))


def test_variant_does_not_hide_other_content_in_caption():
    (msg,) = poll(packet(CARD, FULL, {**ASK, "image_item": IMAGE["image_item"]}))
    assert not msg.get("attachments")


def test_iphone_sized_pdf_through_simulated_wechat_and_actual_document_worker(paired, monkeypatch):
    import httpx
    import test_pdf_delivery as pdf
    from test_weixin_media import CDN, encrypted

    client, gw, wx = paired
    size = round(13.48 * 1024**2)
    monkeypatch.setattr(pdf, "SIZE", size)
    content = encrypted(pdf.pdf_bytes())
    attempts = []

    def exchange(request):
        if request.url.host == "ilinkai.weixin.qq.com":
            return wx(request)
        assert str(request.url.copy_with(query=None)) == CDN
        attempts.append(request.method)
        return httpx.Response(200, content=content)

    link = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
    with client.portal.wrap_async_context_manager(link), patch.object(gw.ilink, "client", link):
        card = variant(len=str(size))
        doc = variant(len=str(size), media=ENCRYPTED)
        wx.messages = [incoming(1, card, doc)]
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        assert not attempts
        wx.messages = [message(2, QUESTION)]
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
    assert attempts == ["GET"]
    gw.cloud.runner.run.assert_awaited_once()
    assert TEXT in gw.cloud.runner.run.await_args.kwargs["parts"][0]["content"]


@pytest.mark.parametrize("prompt", ["看看这样能不能读取", "能收到吗 这个文件？", "收到文件了吗？"])
def test_card_status_questions_do_not_run_an_empty_model_turn(paired, prompt):
    client, gw, wx = paired
    wx.messages = [incoming(1, CARD), message(2, prompt)]
    assert client.portal.call(gw.poll_once)
    deliver(client, gw)
    assert "卡片" in wx.sent[-1][1] and "原件" in wx.sent[-1][1]
    gw.cloud.runner.run.assert_not_awaited()


@pytest.mark.parametrize("ref", [{"svr_id": "42"}, {"message_item": CARD}, {"title": NAME}])
def test_card_and_unresolvable_file_quote_answer_locally_and_keep_pending(paired, ref):
    client, gw, wx = paired
    wx.messages = [incoming(1, FULL), incoming(2, CARD, {**ASK, "ref_msg": ref})]
    assert client.portal.call(gw.poll_once)
    deliver(client, gw)
    assert "引用" in wx.sent[-1][1] and "/attach" not in wx.sent[-1][1]
    assert gw.cloud.status()["media"]["count"] == 1
    gw.cloud.runner.run.assert_not_awaited()
