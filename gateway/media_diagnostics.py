"""Observe authorized iLink file shapes without storing or interpreting their contents."""

import logging
from itertools import islice
from pathlib import PurePosixPath

from . import attachments

_DIAG = logging.getLogger("uvicorn.error.magpiex_media")
_MIB = 1 << 20
_MEDIA_MARKERS = ("media", "aes_key", "full_url", "encrypt_query_param")
_SIZE_BANDS = (
    (100 << 10, "le100k"),
    (_MIB, "le1m"),
    (5 * _MIB, "le5m"),
    (10 * _MIB, "le10m"),
    (20 * _MIB, "le20m"),
    (30 * _MIB, "le30m"),
    (attachments.MAX_DOCUMENT_BYTES, "le100m"),
)


def _size(value):
    if isinstance(value, str) and 0 < len(value) <= 20 and value.isascii() and value.isdecimal():
        value = int(value)
    if type(value) is not int or value <= 0:
        return "unknown"
    return next((label for end, label in _SIZE_BANDS if value <= end), "gt100m")


def _family(name):
    if not isinstance(name, str) or not name or len(name) > 255:
        return "unknown"
    suffix = PurePosixPath(name.rstrip()).suffix.lower()
    if suffix in attachments.DOCS:
        return suffix[1:]
    if suffix in attachments.IMAGES:
        return "photo"
    if suffix in attachments.MOVIES | attachments.AUDIO:
        return "av"
    return "other"


def _locator(media):
    if media is None:
        return "absent"
    if not isinstance(media, dict):
        return "malformed"
    url, param = bool(media.get("full_url")), bool(media.get("encrypt_query_param"))
    if url and param:
        return "both"
    if url:
        return "url"
    return "parameter" if param else "empty"


def _extra_hint(container, exclude):
    """At most 24 direct children. An unfamiliar media location never authorizes a fetch."""
    for name, child in islice(container.items(), 24):
        if name in exclude:
            continue
        if name in _MEDIA_MARKERS:
            return True
        if isinstance(child, dict) and any(marker in child for marker in _MEDIA_MARKERS):
            return True
    return False


def observe_files(msg):
    """Compare direct and quoted files before filtering or collapsing completed copies.

    The protocol doesn't disclose which picker the sender used. Log only coarse,
    allow-listed labels, never raw identifiers, filenames, field names or sizes.
    """
    items = msg["item_list"]
    scope = "overflow" if len(items) > 4 else "single" if len(items) == 1 else "multiple"
    for outer in items[:4]:
        ref = outer.get("ref_msg")
        quote = ref.get("message_item") if isinstance(ref, dict) else None
        for via, item in (("direct", outer), ("quote", quote)):
            if not isinstance(item, dict) or item.get("type") != 4 or item.get("delete_time_ms"):
                continue
            body = item.get("file_item")
            body = body if isinstance(body, dict) else {}
            media = body.get("media")
            completed = item.get("is_completed")
            completion = "yes" if completed is True else "no" if completed is False else "unknown"
            _DIAG.info(
                "magpiex_media stage=file_profile via=%s family=%s size=%s scope=%s locator=%s "
                "has_key=%d has_digest=%d item_complete=%s pending_message=%d "
                "outer_hint=%d item_hint=%d body_hint=%d",
                via,
                _family(body.get("file_name")),
                _size(body.get("len")),
                scope,
                _locator(media),
                isinstance(media, dict) and bool(media.get("aes_key")),
                bool(body.get("md5")),
                completion,
                msg.get("message_state") == 1,
                _extra_hint(msg, {"item_list"}),
                _extra_hint(item, {"file_item", "ref_msg"}),
                _extra_hint(body, {"media"}),
            )
