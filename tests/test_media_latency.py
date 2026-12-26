"""Owner-approved batches may overlap downloads, but never decoders or release partial results."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from gateway import media_pipeline as pipeline
from gateway.ilink import ILinkError


def test_overlap_preserves_order_and_caps_third_request(monkeypatch):
    async def scenario():
        refs = [{"kind": "video", "index": i} for i in range(3)]
        sizes = [8, 8, 4]
        caps, decoded, originals = [], [], []
        second_done = asyncio.Event()
        third_started = asyncio.Event()
        decoding = False

        async def download(ref, limit):
            index = ref["index"]
            caps.append((index, limit))
            if index == 0:
                await second_done.wait()
            elif index == 1:
                second_done.set()
            else:
                assert decoded == [0]
                third_started.set()
            return bytes([index]) * sizes[index]

        async def extract(payload, kind, *, preview):
            nonlocal decoding
            assert not decoding and kind == "video" and preview == "poster"
            decoding = True
            if payload[0] == 1:
                await third_started.wait()
            decoded.append(payload[0])
            decoding = False
            return "ok", [payload]

        monkeypatch.setattr(pipeline, "extract", extract)
        monkeypatch.setattr(pipeline.limits, "MAX_FILE_BYTES", 10)
        monkeypatch.setattr(pipeline.limits, "MAX_BATCH_BYTES", 20)
        async with asyncio.timeout(2):
            parts, pictures = await pipeline.prepare(
                SimpleNamespace(download_media=download), refs, originals=originals
            )
        assert sorted(caps) == [(0, 10), (1, 10), (2, 4)]
        assert decoded == [0, 1, 2]
        assert [p["image_numbers"] for p in parts] == [[1], [2], [3]]
        assert pictures == [bytes([i]) * sizes[i] for i in range(3)]
        assert originals == [(i + 1, "video", pic) for i, pic in enumerate(pictures)]

    asyncio.run(scenario())


def test_exhausted_batch_budget_blocks_third_download(monkeypatch):
    monkeypatch.setattr(pipeline.limits, "MAX_FILE_BYTES", 4)
    monkeypatch.setattr(pipeline.limits, "MAX_BATCH_BYTES", 8)
    monkeypatch.setattr(pipeline, "extract", AsyncMock(return_value=("ok", [b"image"])))
    download = AsyncMock(return_value=b"1234")
    originals = []
    with pytest.raises(pipeline.MediaError, match=pipeline.OVERSIZE):
        asyncio.run(
            pipeline.prepare(
                SimpleNamespace(download_media=download), [{"kind": "video"}] * 3, originals=originals
            )
        )
    assert download.await_count == 2 and not originals


@pytest.mark.parametrize("failure", ["cancel", "invalid", "sensitive", "download"])
def test_failure_or_cancel_drains_other_download_and_discards_batch(monkeypatch, failure):
    async def scenario():
        refs = [{"kind": "video", "index": i} for i in range(3)]
        originals = []
        waiting = asyncio.Event()
        drained = asyncio.Event()
        decoding = asyncio.Event()

        async def download(ref, limit):
            if ref["index"] == 0:
                await waiting.wait()
                if failure == "download":
                    raise ILinkError("private")
                return b"video"
            assert ref["index"] == 1
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                drained.set()

        async def extract(*args, **kwargs):
            decoding.set()
            if failure == "cancel":
                await asyncio.Event().wait()
            if failure == "invalid":
                raise pipeline.MediaError(pipeline.INVALID)
            return "password: synthetic", []

        monkeypatch.setattr(pipeline, "extract", extract)
        async with asyncio.timeout(2):
            run = asyncio.create_task(
                pipeline.prepare(SimpleNamespace(download_media=download), refs, originals=originals)
            )
            if failure == "cancel":
                await decoding.wait()
                run.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await run
            else:
                expected = {
                    "invalid": pipeline.INVALID,
                    "sensitive": pipeline.SECRET,
                    "download": pipeline.UNAVAILABLE,
                }
                with pytest.raises(pipeline.MediaError) as error:
                    await run
                assert str(error.value) == expected[failure]
            assert drained.is_set() and not originals

    asyncio.run(scenario())


def test_no_prefetch_before_reference_validation():
    download = AsyncMock()
    refs = [{"kind": "image"}, {"kind": "file", "name": "unsupported.exe"}]
    with pytest.raises(pipeline.MediaError, match=pipeline.limits.UNSUPPORTED):
        asyncio.run(pipeline.prepare(SimpleNamespace(download_media=download), refs))
    download.assert_not_awaited()
