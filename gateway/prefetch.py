"""One short-lived owner attachment, fetched only after an approved job is queued."""

import asyncio
import logging
from types import SimpleNamespace

from .attachments import MAX_FILE_BYTES, file_limit
from .ilink import ILinkError
from .weixin_media import _TIMEOUT as DOWNLOAD_TIMEOUT

TTL = 60


async def _fetch(ilink, ref):
    try:
        async with asyncio.timeout(DOWNLOAD_TIMEOUT):
            payload = await ilink.download_media(ref, MAX_FILE_BYTES)
            if isinstance(payload, bytes) and 0 < len(payload) <= MAX_FILE_BYTES:
                return payload
    except TimeoutError:
        # The prefetch deadline can cancel the nested download before its own timer fires.
        logging.getLogger(__name__).warning("magpiex_media stage=download reason=deadline action=stop")
        return None
    except Exception:  # noqa: BLE001 - the optional background read must not leak error details
        # Never retain a traceback containing private CDN data or retry an ambiguous failure.
        return None
    return None


class Prefetch:
    def __init__(self):
        self._pending = set()
        self._task = self._timer = self._key = self._link = None
        self._taken = False

    def begin(self, ilink, generation, mid, ref):
        key = (generation, mid, dict(ref))
        if ilink is self._link and self._key == key:
            return
        self.cancel()
        # A document may occupy the entire 100 MiB batch. Read it only after
        # claiming the turn, never alongside a previous job's media buffers.
        if file_limit(ref) > MAX_FILE_BYTES:
            return
        self._link, self._key = ilink, key
        self._timer = asyncio.get_running_loop().call_later(TTL, self.cancel)
        self._task = asyncio.create_task(_fetch(ilink, key[-1]))
        self._pending.add(self._task)
        self._task.add_done_callback(self._pending.discard)

    def take(self, ilink, generation, mid, refs):
        if not self._task or self._taken:
            return ilink
        if (
            ilink is not self._link
            or not refs
            or self._key != (generation, mid, refs[0])
            or self._timer.when() <= asyncio.get_running_loop().time()
        ):
            self.cancel()
            return ilink
        self._taken = True
        timer = self._timer
        first = self._key[-1]

        async def download_media(ref, limit=MAX_FILE_BYTES):
            nonlocal first
            if first is None or ref != first:
                return await ilink.download_media(ref, limit)
            if timer is not self._timer:
                raise ILinkError("Media unavailable")
            first = None
            if limit != MAX_FILE_BYTES:
                self.cancel()
                return await ilink.download_media(ref, limit)
            try:
                payload = await self._task
                if (
                    timer is self._timer
                    and timer.when() > asyncio.get_running_loop().time()
                    and payload is not None
                ):
                    return payload
                raise ILinkError("Media unavailable")
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise ILinkError("Media unavailable") from None
            finally:
                if timer is self._timer:
                    self.cancel()

        return SimpleNamespace(download_media=download_media)

    def cancel(self):
        if self._task:
            self._timer.cancel()
            self._task.cancel()
            self._task = self._timer = self._key = self._link = None
            self._taken = False

    async def close(self):
        self.cancel()
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
