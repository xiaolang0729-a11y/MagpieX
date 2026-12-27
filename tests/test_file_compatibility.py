"""Exercise single-file WeChat handover, real isolated parsers and in-memory transport."""

import asyncio
import logging
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_document_inbox import handle
from test_documents import package, workbook
from test_heif_photos import _photo
from test_media_flow import incoming, picture
from test_pdf_delivery import TEXT, pdf_bytes
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import CDN, ENCRYPTED, PARAM, encrypted

from gateway import attachments, media_pipeline, store

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
NAME = "private-photo.HEIC"
ASK = "描述刚才的照片"
HINT = "a9" * 16


def photo(ready=False, name=NAME, hint=HINT, length=123):
    fields = {"file_name": name, "len": length, "md5": hint}
    if ready:
        fields["media"] = ENCRYPTED
    return {"type": 4, "file_item": fields}


@pytest.mark.parametrize("name", [NAME, "picture.heif", "picture.jpg", "picture", "picture.bin", ""])
def test_sent_as_file_through_download_and_worker(paired, caplog, name):
    client, gw, wx = paired
    caplog.set_level(logging.INFO, logger="uvicorn.error.magpiex_media")
    data = _photo()
    calls = []

    def exchange(request):
        if request.url.host == "ilinkai.weixin.qq.com":
            return wx(request)
        assert str(request.url.copy_with(query=None)) == CDN
        calls.append(request.method)
        return httpx.Response(200, content=encrypted(data))

    link = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
    with client.portal.wrap_async_context_manager(link), patch.object(gw.ilink, "client", link):
        item = photo(True, name, length=len(data))
        item["file_item"]["media"] = {**ENCRYPTED, "full_url": CDN + "?encrypted_query_param=x&other=1"}
        handle(paired, incoming(1, item))
        assert not calls and "提问后才下载" in wx.sent[-1][1]
        handle(paired, message(2, ASK), message(2, ASK))
    assert calls == ["GET"]
    gw.cloud.runner.run.assert_awaited_once()
    call = gw.cloud.runner.run.await_args
    (part,) = call.kwargs["parts"]
    assert part["format"] == "image" and part["image_numbers"] == [1]
    assert "JPEG" in part["content"]
    for label in (
        "action=fallback",
        "waiting_question",
        "reason=received",
        "reason=decoded",
        "reason=prepared",
    ):
        assert label in caplog.text
    for private in (
        NAME,
        PARAM,
        HINT,
        CDN,
        "private-exif",
        "private-xmp",
        "private-icc",
        ENCRYPTED["aes_key"],
    ):
        assert private not in caplog.text + str(call)


def test_photo_only_card_and_matched_later_delivery(paired, caplog):
    _, gw, wx = paired
    caplog.set_level(logging.INFO, logger="uvicorn.error.magpiex_media")
    with patch.object(gw.ilink, "download_media", return_value=picture()) as fetch:
        handle(paired, incoming(1, photo()))
        assert "图片文件卡片" in wx.sent[-1][1] and "/attach" not in wx.sent[-1][1]
        handle(paired, message(2, "能收到吗"))
        assert "尚未取得" in wx.sent[-1][1]
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, incoming(1, photo(True)), incoming(1, photo(True)))
        assert "提问后才下载" in wx.sent[-1][1] and "card_completed" in caplog.text
        fetch.assert_not_awaited()
        handle(paired, message(3, ASK))
        fetch.assert_awaited_once()
        gw.cloud.runner.run.assert_awaited_once()
        assert not gw.cloud.inbox.card


@pytest.mark.parametrize("reason", ["cancel", "expired", "changed_digest", "size", "name"])
def test_no_ambiguous_photo_recovery(paired, monkeypatch, reason):
    _, gw, _ = paired
    handle(paired, incoming(1, photo()))
    if reason == "cancel":
        handle(paired, message(2, "取消附件"))
    if reason == "expired":
        now = store.now()
        monkeypatch.setattr(store, "now", lambda: now + 301)
    fields = {"changed_digest": {"hint": "b8" * 16}, "size": {"length": 1}, "name": {"name": "other.JPG"}}
    handle(paired, incoming(1, photo(True, **fields.get(reason, {}))))
    assert not gw.cloud.status()["media"]["count"]
    gw.cloud.runner.run.assert_not_awaited()


def _prepare(name, data):
    ref = {"kind": "file", "name": name}
    link = SimpleNamespace(download_media=AsyncMock(return_value=data))
    assert attachments.file_limit(ref) == 10 << 20
    return asyncio.run(media_pipeline.prepare(link, [ref]))


@pytest.mark.parametrize("name", ["", "原件", "原件.DAT", "a.bin"])
def test_unknown_suffix_uses_isolated_detection(name):
    assert attachments.format_for({"name": name, "kind": "file"}) == "detect"
    (part,), images = _prepare(name, pdf_bytes())
    assert part["format"] == "pdf" and TEXT in part["content"] and not images


def test_infer_document_type_only_after_package_validation():
    body = "<document><body><p><r><t>目录</t></r></p></body></document>"
    for data, suffix, word in (
        (package({"word/document.xml": body}), "docx", "目录"),
        (workbook('<row><c r="A1"><v>51</v></c></row>'), "xlsx", "51"),
    ):
        (part,), _ = _prepare("原件", data)
        assert part["format"] == suffix and word in part["content"]
    for invalid in (
        package({"word/document.xml": body, "xl/workbook.xml": "<workbook/>"}),
        package({"word/document.xml": body, "word/vbaProject.bin": "private"}),
        package({"word/document.xml": body, "../untrusted": "private"}),
        b"PK\x03\x04private",
        b"private unsupported binary",
        b"MZprivate",
    ):
        with pytest.raises(media_pipeline.MediaError) as exc:
            _prepare("原件.bin", invalid)
        assert "private" not in str(exc.value)


def test_generic_file_cannot_claim_av_or_bypass_the_worker_and_size_checks(monkeypatch):
    for name in ("a.exe", "a.zip", ".exe", "file.exe."):
        assert not attachments.format_for({"kind": "file", "name": name})
    with pytest.raises(media_pipeline.MediaError):
        _prepare("file.bin", bytes((10 << 20) + 1))
    monkeypatch.setattr(
        media_pipeline, "_worker", AsyncMock(return_value=b'{"kind":"video","text":"x","images":[]}')
    )
    with pytest.raises(media_pipeline.MediaError):
        _prepare("file.bin", b"anything")


@pytest.mark.parametrize("fragment", [{"encrypt_query_param": PARAM}, {"aes_key": ENCRYPTED["aes_key"]}])
@pytest.mark.parametrize("reverse", [True, False])
def test_partial_reference_and_confirmed_pdf_use_only_independent_full_item(paired, fragment, reverse):
    _, gw, _ = paired
    data = pdf_bytes()
    card = photo(name="doc.pdf", length=len(data))
    card["file_item"]["media"] = fragment
    whole = photo(True, name="doc.pdf", length=len(data))
    items = (whole, card) if reverse else (card, whole)
    with patch.object(gw.ilink, "download_media", return_value=data) as fetch:
        handle(paired, incoming(1, *items), message(2, "请总结文件"))
        fetch.assert_awaited_once()
    assert fetch.await_args.args[0]["param"] == PARAM
    assert TEXT in gw.cloud.runner.run.await_args.kwargs["parts"][0]["content"]


@pytest.mark.parametrize(
    "hint",
    [
        {"encrypt_query_param": "other"},
        {"full_url": "https://example.invalid/"},
        {"aes_key": "invalid"},
        {"aes_key": ENCRYPTED["aes_key"], "unexpected": "private"},
        {"encrypt_query_param": PARAM, "encrypt_type": 7},
    ],
)
def test_conflicting_fragments_cannot_select_a_file(paired, hint):
    _, gw, _ = paired
    card = photo()
    card["file_item"]["media"] = hint
    with patch.object(gw.ilink, "download_media") as get:
        handle(paired, incoming(1, card, photo(True)))
        get.assert_not_awaited()
    assert gw.cloud.status()["media"]["count"] == 0
    gw.cloud.runner.run.assert_not_awaited()
