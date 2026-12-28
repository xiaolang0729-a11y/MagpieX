"""Production-mode PDF delivery using synthetic messages and only in-memory HTTP."""

from unittest.mock import patch
from urllib.parse import quote

import httpx
import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414 - reuse paired owner fixture
from test_document_media_capacity import _deck
from test_media_flow import deliver, incoming
from test_pptx_structure import many_parts_deck
from test_production import production as production  # noqa: PLC0414 - used by paired
from test_weixin_media import CDN, ENCRYPTED, PARAM, encrypted
from timed_replies import timed_reply

NAME = "示例展会日程 .pdf"
SIZE = 84 * 1024
QUESTION = "总结这份文档内容。"
TEXT = "This is the searchable text of a synthetic notice."


def pdf_bytes():
    """Single-page PDF with a text layer and exact size, without a binary fixture."""
    stream = f"BT /F1 12 Tf 50 720 Td ({TEXT}) Tj ET".encode("ascii")
    objects = (
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    )
    doc = b"%PDF-1.4\n"
    entries = [b"0000000000 65535 f \n"]
    for number, obj in enumerate(objects, 1):
        entries.append(b"%010d 00000 n \n" % len(doc))
        doc += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    doc += (
        b"xref\n0 6\n"
        + b"".join(entries)
        + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % len(doc)
    )
    # Whitespace before startxref preserves the offsets in the cross-reference table.
    before, after = doc.rsplit(b"startxref", 1)
    return before + b" " * (SIZE - len(doc)) + b"startxref" + after


def attachment(media):
    return incoming(1, {"type": 4, "file_item": {"file_name": NAME, "len": str(SIZE), "media": media}})


@pytest.mark.parametrize("scenario", ["ordinary", "prefer_full_url", "retry_503"])
def test_pdf_delivery_once_after_question(paired, scenario):
    client, gw, wx = paired
    pdf = pdf_bytes()
    assert len(pdf) == SIZE
    media = dict(ENCRYPTED)
    if scenario == "prefer_full_url":
        media["encrypt_query_param"] = "stale"
        media["full_url"] = CDN + "?encrypted_query_param=" + quote(PARAM, safe="")
    calls = []

    def exchange(request):
        if request.url.host == "ilinkai.weixin.qq.com":
            return wx(request)
        assert request.method == "GET" and str(request.url.copy_with(query=None)) == CDN
        assert "authorization" not in request.headers
        calls.append(request.url.params.multi_items())
        if scenario == "retry_503" and len(calls) == 1:
            return httpx.Response(503)
        if request.url.params.get("encrypted_query_param") != PARAM:
            return httpx.Response(403)
        return httpx.Response(200, content=encrypted(pdf))

    def poll_and_drain(*messages):
        wx.messages = list(messages)
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)

    gateway_client = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
    with (
        client.portal.wrap_async_context_manager(gateway_client),
        patch.object(gw.ilink, "client", gateway_client),
    ):
        upload, query = attachment(media), message(2, QUESTION)
        poll_and_drain(upload, upload)
        assert len(wx.sent) == 1 and "1 个附件" in wx.sent[0][1]
        assert not calls
        gw.cloud.runner.run.assert_not_awaited()
        poll_and_drain(query, query)
        poll_and_drain(upload, query)  # Redelivery after the response was sent.
    assert calls == [[("encrypted_query_param", PARAM)]] * (2 if scenario == "retry_503" else 1)
    gw.cloud.runner.run.assert_awaited_once()
    call = gw.cloud.runner.run.await_args
    assert call.args == (QUESTION,)
    (part,) = call.kwargs["parts"]
    assert part["format"] == "pdf" and TEXT in part["content"] and not call.kwargs["images"]
    assert NAME not in str(part) and PARAM not in str(part)
    assert len(wx.sent) == 2
    assert timed_reply(wx.sent[-1]) == ("secret-context-2", "模拟草稿")


def test_missing_pdf_reference_rejected_before_download_or_run(paired):
    client, gw, wx = paired
    broken = attachment({})
    wx.messages = [broken, broken]
    with patch.object(gw.ilink, "download_media") as download:
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        download.assert_not_awaited()
    assert len(wx.sent) == 1 and "附件" in wx.sent[0][1] and "收到 1 个附件" not in wx.sent[0][1]
    assert gw.store.get("pending_media") is None
    gw.cloud.runner.run.assert_not_awaited()


def test_two_large_presentations_register_and_reach_one_turn(paired):
    client, gw, wx = paired
    sizes = {"first": 16 << 20, "second": 37 << 20}
    calls = []

    def exchange(request):
        if request.url.host == "ilinkai.weixin.qq.com":
            return wx(request)
        assert str(request.url.copy_with(query=None)) == CDN
        tag = request.url.params["encrypted_query_param"]
        calls.append(tag)
        payload = many_parts_deck(tag) if tag == "second" else _deck(tag, sizes[tag])
        assert len(payload) == sizes[tag]
        return httpx.Response(200, content=encrypted(payload))

    gateway_client = httpx.AsyncClient(transport=httpx.MockTransport(exchange))
    with (
        client.portal.wrap_async_context_manager(gateway_client),
        patch.object(gw.ilink, "client", gateway_client),
    ):
        for n, (tag, size) in enumerate(sizes.items(), 1):
            item = {
                "file_name": f"demo{n}.pptx",
                "len": str(size),
                "media": {**ENCRYPTED, "encrypt_query_param": tag},
            }
            wx.messages = [incoming(n, {"type": 4, "file_item": item})]
            assert client.portal.call(gw.poll_once)
            deliver(client, gw)
            assert f"已收到 {n} 个附件的信息" in wx.sent[-1][1]
        assert not calls
        wx.messages = [message(3, "对比两份演示文稿")]
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
    assert calls == list(sizes)
    gw.cloud.runner.run.assert_awaited_once()
    parts = gw.cloud.runner.run.await_args.kwargs["parts"]
    for part, tag in zip(parts, sizes, strict=True):
        assert part["format"] == "pptx" and tag in part["content"]


@pytest.mark.parametrize(
    "extra,size,reason,notice",
    [
        ({}, SIZE, "missing_media", "缺少附件下载信息"),
        ({"media": None}, SIZE, "null_media", "缺少附件下载信息"),
        ({"media": "private-value"}, SIZE, "media_shape", "无法识别"),
        ({"media": {}}, SIZE, "missing_reference", "缺少附件下载信息"),
        ({}, 13 * 1024**2, "missing_media", "缺少附件下载信息"),
        ({"media": None}, 100 * 1024**2 + 1, "oversize", "100 MiB"),
        ({}, 100 * 1024**2, "missing_media", "缺少附件下载信息"),
        ({}, None, "missing_media", "缺少附件下载信息"),
    ],
)
def test_pdf_card_before_download(paired, extra, size, reason, notice, caplog):
    client, gw, wx = paired
    fields = {"file_name": NAME, **extra}
    if size is not None:
        fields["len"] = str(size)
    card = incoming(1, {"type": 4, "file_item": fields})
    wx.messages = [card, card]
    with patch.object(gw.ilink, "download_media") as download:
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)
        download.assert_not_awaited()
    assert len(wx.sent) == 1 and notice in wx.sent[0][1]
    assert f"stage=metadata reason={reason}" in caplog.text
    assert all(s not in caplog.text + wx.sent[0][1] for s in (NAME, "private-value"))
    assert gw.store.get("pending_media") is None
    gw.cloud.runner.run.assert_not_awaited()
