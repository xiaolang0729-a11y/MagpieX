"""Synthetic prefetch lifetimes. Never contact the CDN."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest

from gateway import media_pipeline, prefetch
from gateway.ilink import ILinkError

REF = {"kind": "image", "id": 1}
NEXT = {"kind": "image", "id": 2}
LIMIT = prefetch.MAX_FILE_BYTES


def test_overlap_with_prior_turn_then_reuse_once_in_batch(monkeypatch):
    async def scenario():
        slot = prefetch.Prefetch()
        link = SimpleNamespace(download_media=AsyncMock(side_effect=[b"one", b"two", b"three"]))
        decode = AsyncMock(side_effect=[("first", []), ("second", [])])
        monkeypatch.setattr(media_pipeline, "extract", decode)
        slot.begin(link, 1, "next", REF)
        await asyncio.sleep(0)
        slot.begin(link, 1, "next", dict(REF))
        link.download_media.assert_awaited_once_with(REF, LIMIT)
        decode.assert_not_called()
        refs = [dict(REF), NEXT]
        proxy = slot.take(link, 1, "next", refs)
        assert slot.take(link, 1, "next", refs) is link
        parts, _ = await media_pipeline.prepare(proxy, refs)
        assert [p["content"] for p in parts] == ["first", "second"]
        assert [c.args[0] for c in decode.await_args_list] == [b"one", b"two"]
        assert await proxy.download_media(REF, LIMIT) == b"three"
        assert link.download_media.await_args_list == [
            call(REF, LIMIT),
            call(NEXT, LIMIT),
            call(REF, LIMIT),
        ]
        await slot.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("mismatch", ["link", "generation", "job", "ref", "empty", "expired"])
def test_stale_or_different_claim_discards_bytes(monkeypatch, mismatch):
    async def scenario():
        slot = prefetch.Prefetch()
        link = SimpleNamespace(download_media=AsyncMock(return_value=b"private"))
        if mismatch == "expired":
            monkeypatch.setattr(prefetch, "TTL", 0)
        slot.begin(link, 1, "next", REF)
        await asyncio.sleep(0)
        target = SimpleNamespace() if mismatch == "link" else link
        generation = 2 if mismatch == "generation" else 1
        mid = "other" if mismatch == "job" else "next"
        refs = [] if mismatch == "empty" else [NEXT if mismatch == "ref" else REF]
        assert slot.take(target, generation, mid, refs) is target
        assert slot.take(link, 1, "next", [REF]) is link
        await slot.close()

    asyncio.run(scenario())


def test_reduced_limit_bypasses_prefetch():
    async def scenario():
        slot = prefetch.Prefetch()
        link = SimpleNamespace(download_media=AsyncMock(side_effect=[b"private", b"ok"]))
        slot.begin(link, 1, "next", REF)
        await asyncio.sleep(0)
        proxy = slot.take(link, 1, "next", [REF])
        assert await proxy.download_media(REF, 2) == b"ok"
        assert link.download_media.await_args_list[-1] == call(REF, 2)
        await slot.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("error", ["transport", "timeout", "invalid", "unexpected"])
def test_failed_prefetch_does_not_retry_or_expose_details(monkeypatch, error, caplog):
    async def scenario():
        async def fetch(*args):
            if error == "timeout":
                await asyncio.Event().wait()
            if error == "invalid":
                return b""
            raise (ILinkError if error == "transport" else ValueError)("private")

        monkeypatch.setattr(prefetch, "DOWNLOAD_TIMEOUT", 0.01)
        slot = prefetch.Prefetch()
        link = SimpleNamespace(download_media=AsyncMock(side_effect=fetch))
        slot.begin(link, 1, "next", REF)
        proxy = slot.take(link, 1, "next", [REF])
        async with asyncio.timeout(2):
            with pytest.raises(media_pipeline.MediaError) as err:
                await media_pipeline.prepare(proxy, [REF])
        assert str(err.value) == media_pipeline.UNAVAILABLE
        link.download_media.assert_awaited_once()
        await slot.close()

    asyncio.run(scenario())
    assert "private" not in caplog.text
    if error == "timeout":
        assert "stage=download reason=deadline" in caplog.text


@pytest.mark.parametrize("action", ["caller", "revoke", "close", "replace"])
def test_cancel_drains_pending_download_and_never_releases_old_bytes(action):
    async def scenario():
        slot = prefetch.Prefetch()
        started, drained = asyncio.Event(), asyncio.Event()

        async def fetch(ref, limit):
            if ref == NEXT:
                return b"new"
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                drained.set()

        link = SimpleNamespace(download_media=fetch)
        slot.begin(link, 1, "next", REF)
        proxy = slot.take(link, 1, "next", [REF])
        waiter = asyncio.create_task(proxy.download_media(REF, LIMIT))
        async with asyncio.timeout(2):
            await started.wait()
            await asyncio.sleep(0)
            if action == "caller":
                waiter.cancel()
            elif action == "close":
                await slot.close()
            elif action == "replace":
                slot.begin(link, 1, "later", NEXT)
            else:
                slot.cancel()
            with pytest.raises(asyncio.CancelledError if action == "caller" else ILinkError):
                await waiter
            assert drained.is_set()
            if action == "replace":
                proxy = slot.take(link, 1, "later", [NEXT])
                assert await proxy.download_media(NEXT, LIMIT) == b"new"
        await slot.close()

    asyncio.run(scenario())
