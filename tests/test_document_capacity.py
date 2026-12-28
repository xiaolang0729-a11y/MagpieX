"""Capacity boundaries for supported documents, without involving a real owner or CDN."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import test_pdf_delivery as pdf

from gateway import attachments, media_pipeline, prefetch

MIB = 1 << 20
PDF = {"kind": "file", "name": "展会日程 .PDF"}
VIDEO = {"kind": "video"}


def test_only_supported_document_references_receive_larger_allowance():
    assert attachments.MAX_DOCUMENT_BYTES == 100 * MIB
    assert (attachments.MAX_FILE_BYTES, attachments.MAX_BATCH_BYTES) == (10 * MIB, 20 * MIB)
    for suffix in (".pDF", ".DOC", ".docx", ".xLs", ".xlsx", ".PPT", ".pptx", ".csv", ".txt"):
        assert attachments.file_limit({**PDF, "name": "文档" + suffix}) == 100 * MIB
    for ref in (VIDEO, {"kind": "voice"}, {**VIDEO, "name": "x.pdf"}, {"kind": "file"}):
        assert attachments.file_limit(ref) == 10 * MIB
    for suffix in (".pdf.exe", ".jpg", ".mp4", ".wav", ".xlsm", ".pptm", ".docm"):
        assert attachments.file_limit({**PDF, "name": "其他" + suffix}) == 10 * MIB


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
@pytest.mark.parametrize("size", [13 * MIB, 30 * MIB, 100 * MIB])
def test_large_pdf_through_production_decoder(monkeypatch, size):
    monkeypatch.setattr(pdf, "SIZE", size)
    content = pdf.pdf_bytes()
    assert len(content) == size
    link = SimpleNamespace(download_media=AsyncMock(return_value=content))
    parts, images = asyncio.run(media_pipeline.prepare(link, [PDF]))
    link.download_media.assert_awaited_once_with(PDF, 100 * MIB)
    assert not images and parts[0]["format"] == "pdf" and pdf.TEXT in parts[0]["content"]


@pytest.mark.parametrize("kind,size", [(".pdf", 100 * MIB + 1), ("image", 10 * MIB + 1)])
def test_reject_oversized_payload_before_worker_launch(monkeypatch, kind, size):
    launch = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(media_pipeline.MediaError):
        asyncio.run(media_pipeline.extract(bytes(size), kind))
    launch.assert_not_called()


def test_document_reads_do_not_run_ahead_and_charge_actual_bytes(monkeypatch):
    events = []
    refs = [VIDEO, PDF, PDF]
    sizes = iter([2, 27, 1])

    async def fetch(ref, limit):
        events.append(("get", limit))
        return bytes(next(sizes))

    async def decode(payload, *args, **kwargs):
        await asyncio.sleep(0)
        events.append(("decode", len(payload)))
        return "ok", []

    monkeypatch.setattr(attachments, "MAX_FILE_BYTES", 10)
    monkeypatch.setattr(attachments, "MAX_DOCUMENT_BYTES", 30)
    monkeypatch.setattr(media_pipeline, "extract", decode)
    parts, _ = asyncio.run(media_pipeline.prepare(SimpleNamespace(download_media=fetch), refs))
    assert len(parts) == 3
    assert events == [("get", 10), ("decode", 2), ("get", 28), ("decode", 27), ("get", 1), ("decode", 1)]


@pytest.mark.parametrize("sizes", [(30,), (29, 2)])
def test_over_budget_mixed_batch_never_publishes_partial_results(monkeypatch, sizes):
    monkeypatch.setattr(attachments, "MAX_DOCUMENT_BYTES", 30)
    monkeypatch.setattr(media_pipeline, "extract", AsyncMock(return_value=("ok", [])))
    fetch = AsyncMock(side_effect=[bytes(size) for size in sizes])
    originals = []
    with pytest.raises(media_pipeline.MediaError, match="拆分"):
        asyncio.run(
            media_pipeline.prepare(SimpleNamespace(download_media=fetch), [PDF, VIDEO], originals=originals)
        )
    assert fetch.await_count == len(sizes) and not originals


def test_document_prefetch_does_not_overlap_a_previous_cloud_turn():
    async def scenario():
        slot = prefetch.Prefetch()
        link = SimpleNamespace(download_media=AsyncMock(return_value=b"document"))
        slot.begin(link, 1, "job", PDF)
        await asyncio.sleep(0)
        link.download_media.assert_not_awaited()
        assert slot.take(link, 1, "job", [PDF]) is link
        await slot.close()

    asyncio.run(scenario())
