"""Synthetic WeChat input through owner admission, sandbox and the outbox."""

from unittest.mock import AsyncMock, patch

import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_document_inbox import handle, offer, upload
from test_document_variants import variant
from test_file_quotes import quote
from test_legacy_office import cfb, word_streams, workbook
from test_media_flow import incoming, picture
from test_pdf_delivery import pdf_bytes
from test_presentation_input import binary_deck, xml_deck, xml_slide
from test_production import bind
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import ENCRYPTED, PARAM

from gateway import attachments, store
from gateway.ilink import ILinkError

PHOTO = variant(file_name="private.jpg", media=ENCRYPTED)
PDF = variant(file_name="private.pdf", media=ENCRYPTED)
CARD = variant(file_name="private-other.pdf", len=str(84 << 10), md5="ab" * 16)
DOC = variant(file_name="private.doc", media=ENCRYPTED)
BAD = variant(file_name="private.exe", media=ENCRYPTED)
ASK = "仅处理已收 分别总结"


def pending(gw):
    return gw.cloud.status()["media"]["count"]


def test_replay_jpg_pdf_broken_pdf_doc_and_submit_only_by_choice(paired, caplog):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media") as download:
        for i, (item, count) in enumerate([(PHOTO, 1), (PDF, 2), (CARD, 2), (DOC, 3)], 1):
            handle(paired, incoming(i, item))
            assert pending(gw) == count
            notice = wx.sent[-1][1]
            if i == 3:
                assert "已保留 2 件" in notice and "缺少附件下载信息" in notice
        assert "1 图片、2 PDF、3 DOC" in notice and "仅处理已收" in notice
        assert all(v not in notice + caplog.text for v in ("private.", PARAM, "ab" * 16))
        handle(paired, message(5, "对比这三份"), message(6, "进度"))
        assert pending(gw) == 3
        download.assert_not_awaited()
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, message(7, "取消附件"))
        assert pending(gw) == 0


@pytest.mark.parametrize("broken", [CARD, BAD, variant(len=str(101 << 20), media=ENCRYPTED)])
def test_wait_for_owner_no_incomplete_comparison_then_one_download(paired, broken):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as download:
        handle(paired, incoming(1, PDF), incoming(2, broken), message(3, "对比文档"))
        assert "已保留 1 件" in wx.sent[-1][1]
        download.assert_not_awaited()
        handle(paired, message(4, ASK), message(4, ASK))
        download.assert_awaited_once()
        gw.cloud.runner.run.assert_awaited_once()
        assert [p["format"] for p in gw.cloud.runner.run.await_args.kwargs["parts"]] == ["pdf"]
        assert pending(gw) == 0


def test_multiple_items_one_envelope_require_explicit_choice(paired):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media", side_effect=[pdf_bytes(), picture()]) as download:
        handle(paired, incoming(1, PDF, CARD, PHOTO))
        assert pending(gw) == 2 and "本条第 2 件" in wx.sent[-1][1]
        handle(paired, message(2, "继续处理"))
        assert pending(gw) == 2
        download.assert_not_awaited()
        handle(paired, message(3, "分别总结"))
        assert [p["format"] for p in gw.cloud.runner.run.await_args.kwargs["parts"]] == ["pdf", "image"]


def test_same_name_conflict_does_not_extract_a_sibling(paired):
    _, gw, _ = paired
    handle(
        paired, incoming(1, CARD, variant(**{**CARD["file_item"], "md5": "ff" * 16, "media": ENCRYPTED}))
    )
    assert pending(gw) == 0


def test_late_delivery_updates_only_matching_card_once(paired):
    _, gw, wx = paired
    handle(paired, incoming(1, PHOTO), incoming(2, CARD))
    handle(paired, incoming(2, variant(file_name="different.pdf", media=ENCRYPTED)))
    assert pending(gw) == 1
    full = incoming(2, variant(**CARD["file_item"], media=ENCRYPTED))
    handle(paired, full, full)
    assert pending(gw) == 2 and "1 图片、2 PDF" in wx.sent[-1][1]
    gw.cloud.runner.run.assert_not_awaited()


@pytest.mark.parametrize("step", ["download", "parse"])
def test_worker_failure_retains_other_references(paired, step):
    _, gw, wx = paired
    failure = ILinkError("private download") if step == "download" else b"bad pdf"
    with patch.object(gw.ilink, "download_media", side_effect=[picture(), failure, picture(), pdf_bytes()]):
        handle(paired, incoming(1, PHOTO), incoming(2, PDF), incoming(3, PDF), message(4, "三份对比"))
        assert pending(gw) == 2
        assert "原第 2 件" in wx.sent[-1][1] and "private" not in wx.sent[-1][1]
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, message(5, ASK))
        assert [p["format"] for p in gw.cloud.runner.run.await_args.kwargs["parts"]] == ["image", "pdf"]


@pytest.mark.parametrize("followup", ["继续处理第二件", "继续处理第 2 件"])
def test_numbered_retry_after_second_pptx_fails_is_local_and_keeps_first(paired, followup):
    _, gw, wx = paired
    first = variant(file_name="private-a.pptx", media=ENCRYPTED)
    second = variant(file_name="private-b.pptx", media=ENCRYPTED)
    deck = xml_deck(xml_slide())
    with patch.object(gw.ilink, "download_media", side_effect=[deck, b"bad pptx", deck]) as download:
        handle(paired, incoming(1, first), incoming(2, second), message(3, "两份对比"))
        before = gw.store.get(attachments.KEY)
        assert "原第 2 件" in wx.sent[-1][1] and pending(gw) == 1
        assert "失败件已移出清单" in wx.sent[-1][1]
        handle(paired, message(4, followup))
        notice = wx.sent[-1][1]
        assert "按原编号重试" in notice and "当前清单：1 PPTX" in notice
        assert "补发" in notice and "仅处理已收 总结内容" in notice and "private" not in notice
        after = gw.store.get(attachments.KEY)
        assert after == {**before, "source": after["source"]}
        assert download.await_count == 2
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, message(5, ASK))
        assert download.await_count == 3
        assert download.await_args.args[0]["name"] == "private-a.pptx"
        gw.cloud.runner.run.assert_awaited_once()
        assert len(gw.cloud.runner.run.await_args.kwargs["parts"]) == 1 and not pending(gw)


def test_numbered_retry_does_not_select_a_renumbered_sibling(paired):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media") as download:
        handle(paired, incoming(1, PDF, BAD, PHOTO), message(2, "继续处理第二件"))
        notice = wx.sent[-1][1]
        assert "按原编号重试" in notice and "当前清单：1 PDF、2 图片" in notice
        assert pending(gw) == 2
        handle(paired, message(3, "取消附件"))
        assert pending(gw) == 0
        download.assert_not_awaited()
        gw.cloud.runner.run.assert_not_awaited()


def test_numbered_retry_after_replacement_lets_owner_confirm_full_list(paired):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media", side_effect=[pdf_bytes(), picture(), pdf_bytes()]) as dl:
        handle(paired, incoming(1, PDF, BAD, PHOTO), incoming(2, PDF))
        handle(paired, message(3, "继续处理第二件"))
        notice = wx.sent[-1][1]
        assert "当前清单：1 PDF、2 图片、3 PDF" in notice
        assert "清单已齐" in notice and "仅处理已收 总结内容" in notice
        assert "取消附件" not in notice and "补发" not in notice
        assert pending(gw) == 3
        dl.assert_not_awaited()
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, message(4, ASK))
        assert [p["format"] for p in gw.cloud.runner.run.await_args.kwargs["parts"]] == [
            "pdf",
            "image",
            "pdf",
        ]


@pytest.mark.parametrize("new_message,count", [(message(4, "取消附件"), 0), (incoming(4, PHOTO), 1)])
def test_newer_batch_or_cancel_wins_over_late_failure(paired, new_message, count):
    _, gw, _ = paired
    gw.ilink.download_media = AsyncMock(side_effect=ILinkError("broken"))
    handle(paired, incoming(1, PDF), incoming(2, PDF), message(3, "概括"), new_message)
    assert pending(gw) == count
    if count:
        assert attachments.format_for(gw.store.get(attachments.KEY)["refs"][0]) == "image"


def test_partial_offer_supplements_preserved_group(paired):
    c, gw, wx = paired
    handle(paired, incoming(1, PHOTO), incoming(2, CARD))
    code = offer(paired, 3, explicit=True)
    assert upload(c, code, b"sample text").status_code == 200
    assert pending(gw) == 2
    with patch.object(gw.ilink, "download_media", return_value=picture()) as download:
        handle(paired, message(4, "总结文件"))
        assert "1 图片、2 TXT" in wx.sent[-1][1]
        download.assert_not_awaited()
        handle(paired, message(5, ASK))
        download.assert_awaited_once()
        assert gw.cloud.runner.run.await_args.kwargs["parts"][1]["content"] == "sample text"
        assert not gw.cloud.inbox.content


def test_cancel_invalidates_offer_and_never_revives_partial(paired):
    c, gw, _ = paired
    handle(paired, incoming(1, PDF), incoming(2, CARD))
    code = offer(paired, 3, explicit=True)
    handle(paired, message(4, "取消附件"))
    assert not pending(gw) and upload(c, code).status_code != 200
    handle(paired, message(5, ASK))
    gw.cloud.runner.run.assert_not_awaited()


def test_expiry_is_not_extended_by_errors_or_questions(paired, monkeypatch):
    _, gw, _ = paired
    t = store.now()
    monkeypatch.setattr(store, "now", lambda: t)
    handle(paired, incoming(1, PDF))
    t += 250
    handle(paired, incoming(2, CARD), message(3, "总结附件"))
    t += 51
    handle(paired, message(4, ASK))
    assert not pending(gw)
    gw.cloud.runner.run.assert_not_awaited()


def test_uploaded_content_survives_remote_sibling_parse_error(paired):
    c, gw, _ = paired
    code = offer(paired, 1, explicit=True)
    assert upload(c, code, b"sample text").status_code == 200
    with patch.object(gw.ilink, "download_media", return_value=b"bad pdf"):
        handle(paired, incoming(2, PDF), message(3, "分别总结"))
        assert pending(gw) == 1 and gw.cloud.inbox.content
        handle(paired, message(4, ASK))
        assert gw.cloud.runner.run.await_args.kwargs["parts"][0]["content"] == "sample text"
        assert not gw.cloud.inbox.content


def test_cancel_after_fourth_missing_card_clears_full_group(paired):
    _, gw, wx = paired
    handle(paired, incoming(1, PDF), incoming(2, PHOTO), incoming(3, DOC), incoming(4, CARD))
    assert pending(gw) == 3 and "已满 3 件" in wx.sent[-1][1]
    handle(paired, message(5, "取消附件"))
    assert not pending(gw) and "已取消这组附件" in wx.sent[-1][1]
    gw.cloud.runner.run.assert_not_awaited()


def test_failed_inventory_superseded_before_delivery(paired):
    client, gw, wx = paired
    wx.messages = [incoming(1, PDF), incoming(2, PHOTO), message(3, "总结")]
    client.portal.call(gw.poll_once)
    with patch.object(gw.ilink, "download_media", side_effect=ILinkError("broken")):
        assert client.portal.call(gw.cloud_once, "run")
    assert pending(gw) == 1
    handle(paired, message(4, "取消附件"))
    assert len(wx.sent) == 1 and "已取消这组附件" in wx.sent[-1][1]
    assert not pending(gw)


def test_previous_missing_document_blocks_incomplete_comparison(paired):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as download:
        handle(paired, incoming(1, CARD), incoming(2, PDF), message(3, "比较这两个文档"))
        assert pending(gw) == 1 and "缺少附件下载信息" in wx.sent[-1][1]
        handle(paired, message(4, "继续处理"), message(5, "继续处理"), message(6, "仅处理已收"))
        assert pending(gw) == 1
        download.assert_not_awaited()
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, message(7, "提取要点"))
        download.assert_awaited_once()


@pytest.mark.parametrize(
    "fmt,raw,needle",
    [
        ("doc", cfb(word_streams()), "报价单"),
        ("xls", workbook(), "合计"),
        ("ppt", binary_deck(), "中文标题"),
        ("pptx", xml_deck(xml_slide()), "项目计划"),
    ],
)
def test_office_download_to_runner(paired, fmt, raw, needle):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media", return_value=raw):
        handle(
            paired, incoming(1, variant(file_name="private." + fmt, media=ENCRYPTED)), message(2, "总结")
        )
    gw.cloud.runner.run.assert_awaited_once()
    (part,) = gw.cloud.runner.run.await_args.kwargs["parts"]
    assert part["format"] == fmt and needle in part["content"]
    assert "private." not in str(part) + wx.sent[-1][1]


def test_unpaired_self_hosted_gateway_never_advertises_an_unavailable_inbox(production):
    start, wx, _, home = production
    with start() as client:
        bind(client, home)
        gw = client.app.state.gateway
        gw.enable_feedback()
        unpaired = client, gw, wx
        assert gw.cloud.inbox is None
        handle(unpaired, incoming(1, PDF), incoming(2, CARD))
        assert "仅处理已收" in wx.sent[-1][1] and "补传文件" not in wx.sent[-1][1]
        handle(unpaired, message(3, "/status"))
        assert "当前清单" in wx.sent[-1][1] and "补传文件" not in wx.sent[-1][1]
        handle(unpaired, message(4, "补传文件"))
        assert "未启用网页补传" in wx.sent[-1][1] and pending(gw) == 1
        handle(unpaired, quote(5, {"svr_id": "999"}, question="总结该文档"))
        assert "无法从这条引用" in wx.sent[-1][1] and pending(gw) == 1
        assert not (home / "calls").exists()
        handle(unpaired, message(6, "/cancel"))
        assert not pending(gw)


def test_paired_gateway_offers_upload_after_single_document_download_error(paired):
    _, gw, wx = paired
    with patch.object(gw.ilink, "download_media", side_effect=ILinkError("unavailable")):
        handle(paired, incoming(1, PDF), message(2, "概括"))
        assert "补传文件" in wx.sent[-1][1]
        gw.cloud.runner.run.assert_not_awaited()
