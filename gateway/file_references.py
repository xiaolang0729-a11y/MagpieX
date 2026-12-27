"""Match an iLink quote to an unconsumed document in the same private conversation.

IDs are opaque decimal strings. A name or size can rule a match out,
but neither it nor quoted text can select a document.
"""

import logging
import re

from . import attachments, weixin_media
from . import store as storage
from .store import digest

_LOG = logging.getLogger(__name__)
_DIAG = logging.getLogger("uvicorn.error.magpiex_media")
NATIVE_HINT = "若「聊天」和「手机文件」都试过了，无需反复发送。"
UNAVAILABLE = "无法从这条引用取得文件，未读取其他附件。" + NATIVE_HINT
FILE_QUESTION = re.compile(
    r"^(?:请|帮我|麻烦)*(?:总结|分析|概括|提取|解读|读取|阅读|翻译|处理|看看).{0,10}(?:文件|文档|附件|PDF)",
    re.IGNORECASE,
)
_OTHER_CONTENT = {"image_item", "voice_item", "video_item", "tool_call_start_item", "tool_call_result_item"}


def _id(value):
    if type(value) not in (str, int):
        return None
    value = str(value).strip()
    if re.fullmatch(r"[1-9][0-9]{0,19}", value) and int(value) < 2**64:
        return value
    return None


def _checksum(value):
    if isinstance(value, str) and re.fullmatch("[0-9a-fA-F]{32}", value):
        return value.lower()
    return None


def _identity(ids, fields):
    name, size = fields.get("file_name"), fields.get("len")
    if name not in (None, ""):
        if not isinstance(name, str) or len(name) > 255 or re.search(r"[\ud800-\udfff]", name):
            return None
        name = digest(name)
    if size not in (None, ""):
        if type(size) not in (str, int) or not re.fullmatch(r"[0-9]{1,20}", str(size)):
            return None
        size = int(size)
    identity = {"ids": ids, "name": name or None, "size": size or None}
    # A valid digest can veto a conflicting rendition, never select one.
    checksum = _checksum(fields.get("md5"))
    if checksum:
        identity["content_hint"] = digest("file-md5:" + checksum)
    return identity


def _conflicting_content(a, b):
    left, right = a.get("content_hint"), b.get("content_hint")
    return left is not None and right is not None and left != right


def single_document(item, mid):
    """Do not index an ambiguous envelope or a message containing a command."""
    if (
        type(item.get("type")) is not int
        or item["type"] != 4
        or not isinstance(item.get("file_item"), dict)
        or "text_item" in item
        or _OTHER_CONTENT.intersection(item)
    ):
        return None
    primary, secondary = _id(mid), _id(item.get("msg_id"))
    if not primary or (item.get("msg_id") not in (None, "") and not secondary):
        return None
    return _identity([primary, secondary] if secondary else [primary], item["file_item"])


def merge_delivery(card, delivery):
    """Same envelope and document. The item ID can be absent in either delivery."""
    if not card or not delivery or any(card[k] != delivery[k] for k in ("name", "size")):
        return None
    if _conflicting_content(card, delivery):
        return None
    shorter, longer = sorted((card, delivery), key=lambda d: len(d["ids"]))
    if longer["ids"][: len(shorter["ids"])] != shorter["ids"]:
        return None
    return {**shorter, **longer}


def _has_media(item):
    body = item.get("file_item")
    media = body.get("media") if isinstance(body, dict) else None
    return isinstance(media, dict) and bool(
        media.get("aes_key") and (media.get("full_url") or media.get("encrypt_query_param"))
    )


def report_ingress(items, outcome, *, batch=None, identity=None):
    """Log fixed categories only. Batch observations never influence admission or persist."""
    if batch is not None and identity and identity["name"] and identity["size"]:
        mid = identity["ids"][0]
        incomplete = outcome in ("rejected", "unfinished_item", "unfinished_message")
        if mid in batch:
            previous, was_incomplete = batch[mid]
            if not merge_delivery(previous, identity):
                relation = "conflict"
            elif was_incomplete and not incomplete:
                relation = "completion"
                outcome = "same_poll_completion"
            elif not was_incomplete and incomplete:
                relation = "regression"
            else:
                relation = "repeat_incomplete" if incomplete else "repeat_ready"
            _DIAG.info("magpiex_media stage=repeat scope=same_poll relation=%s", relation)
        # Poll-local observation only, bounded independently of the number of messages.
        if mid in batch or len(batch) < 128:
            batch[mid] = (identity, incomplete)
    # Limit repeated signals for a batch of identical attachment types.
    seen = set()
    for item in items:
        if item.get("type") not in (2, 4):
            continue
        via = "image" if item["type"] == 2 else "file"
        body = item.get(via + "_item")
        body = body if isinstance(body, dict) else {}
        name = body.get("file_name")
        photo = via == "image" or (
            isinstance(name, str) and attachments.format_for({"kind": via, "name": name}) == "image"
        )
        kind = "photo" if photo else "file"
        media = body.get("media")
        present = isinstance(media, dict) and (media.get("full_url") or media.get("encrypt_query_param"))
        if present and (via == "image" or media.get("aes_key")):
            state = "present"
        else:
            state = "absent" if media is None else "partial"
        label = (kind, via, state)
        if label not in seen:
            seen.add(label)
            _DIAG.info("magpiex_media stage=ingress kind=%s via=%s media=%s result=%s", *label, outcome)


def report_shape(items, reason):
    """Report only aggregate counts for a bound owner. Never log IDs or field values."""
    files = media = quoted = quoted_files = extra_media = 0
    for item in items:
        if item.get("type") == 4:
            files += 1
            media += _has_media(item)
            extra_media += isinstance(item.get("media"), dict)
        ref = item.get("ref_msg")
        doc = ref.get("message_item") if isinstance(ref, dict) else None
        if isinstance(doc, dict) and doc.get("type") == 4:
            quoted_files += 1
            quoted += _has_media(doc)
    if files or quoted_files:
        _LOG.warning(
            "magpiex_media stage=envelope reason=%s items=%d files=%d with_media=%d quoted_media=%d "
            "quoted_files=%d item_media=%d",
            reason,
            len(items),
            files,
            media,
            quoted,
            quoted_files,
            extra_media,
        )


def completed_sibling(items, mid):
    """An unfinished placeholder may accompany its explicitly finished, self-contained copy."""
    if len(items) != 2 or any(
        item.get("type") != 4
        or item.keys() - {"type", "msg_id", "is_completed", "create_time_ms", "update_time_ms", "file_item"}
        for item in items
    ):
        return None
    card, full = items if items[0].get("is_completed") is False else items[::-1]
    item_id = _id(card.get("msg_id"))
    if (
        card.get("is_completed") is not False
        or full.get("is_completed") is not True
        or not item_id
        or item_id != _id(full.get("msg_id"))
        or not _has_media(full)
        or not isinstance(card.get("file_item"), dict)
        or card["file_item"].keys() - {"file_name", "len", "md5", "media"}
    ):
        return None
    # Reuse all ordinary name, length, format, digest, and empty-card checks.
    # Keep only the original finished item, never fields from the unfinished one.
    if len(prefer_complete(items, mid)) == 1:
        return [full]
    return None


def prefer_complete(items, mid):
    """Collapse one placeholder and one complete rendition in a single envelope.

    Unlike the plugin's first-usable-media search, never pick a file from a
    mixed batch, discard a question, or assemble credentials from different items.
    The normal parser still enforces format, size, key and CDN validation.
    """
    if len(items) not in (2, 3):
        return items
    files = [i for i in items if i.get("type") == 4]
    texts = [i for i in items if i.get("type") == 1]
    if len(files) + len(texts) != len(items) or len(texts) > 1:
        return items
    if any(i.get("ref_msg") is not None or not single_document(i, mid) for i in files):
        return items
    if texts and ("file_item" in texts[0] or _OTHER_CONTENT.intersection(texts[0])):
        return items
    quoted = bool(texts and texts[0].get("ref_msg") is not None)
    if quoted:
        quote = unpack_quote(texts[0])
        if len(files) != 1 or quote is None or quote[1] is not None:
            return items
        ref = texts[0]["ref_msg"]
        card, full = files[0], ref["message_item"]
        if ref.get("svr_id") not in (None, ""):
            server_id = _id(ref["svr_id"])
            if not server_id or (card.get("msg_id") and _id(card["msg_id"]) != server_id):
                return items
    else:
        if len(files) != 2 or sum(map(_has_media, files)) != 1:
            return items
        card, full = sorted(files, key=_has_media)
    placeholder = card["file_item"]
    if not _has_media(full) or not weixin_media.agrees_with_file(
        placeholder.get("media"), full["file_item"]
    ):
        return items
    identity = merge_delivery(single_document(card, mid), single_document(full, mid))
    if not identity or not identity["name"] or not identity["size"]:
        return items
    name = placeholder["file_name"]
    if not attachments.is_recoverable({"kind": "file", "name": name}):
        return items
    # In the same envelope, even conflicting malformed values veto a pair.
    # Valid digests were compared case-insensitively by merge_delivery above.
    left, right = placeholder.get("md5"), full["file_item"].get("md5")
    if left and right and left != right and not (_checksum(left) and _checksum(right)):
        return items
    if quoted:
        return texts
    # Retain any unique item ID for an explicit follow-up quote.
    if len(identity["ids"]) == 2:
        full = {**full, "msg_id": identity["ids"][1]}
    return [full, *texts]


def unpack_quote(outer):
    """Return the owner's own text and either inline metadata or a lookup request."""
    ref = outer.get("ref_msg")
    if (
        not isinstance(ref, dict)
        or type(outer.get("type")) is not int
        or outer["type"] != 1
        or ref.get("partial_text") is not None
        or "file_item" in outer
        or _OTHER_CONTENT.intersection(outer)
    ):
        return None
    doc = ref.get("message_item")
    if doc is None:
        doc = {}
    if (
        not isinstance(doc, dict)
        or ("type" in doc and (type(doc["type"]) is not int or doc["type"] != 4))
        or doc.get("is_completed", True) is not True
        or doc.get("delete_time_ms")
        or _OTHER_CONTENT.intersection(doc)
        or "ref_msg" in doc
        or "text_item" in doc
    ):
        return None
    body = doc.get("file_item", {})
    if not isinstance(body, dict) or (body and doc.get("type") != 4):
        return None
    text = {k: v for k, v in outer.items() if k != "ref_msg"}
    media = body.get("media")
    if media is not None and not isinstance(media, dict):
        return None
    if body.get("file_name") and _has_media(doc):
        # All ordinary validation, download host and size checks still apply.
        return [text, {"type": 4, "file_item": body}], None
    ids = []
    for raw in (ref.get("svr_id"), doc.get("msg_id")):
        if raw not in (None, ""):
            value = _id(raw)
            if not value:
                return None
            ids.append(value)
    if not ids and doc.get("type") != 4:
        # A title alone cannot be matched. Answer an explicit file question
        # locally without interpreting or persisting anything from the title.
        question = outer.get("text_item")
        owner_text = question.get("text") if isinstance(question, dict) else None
        if not (
            isinstance(ref.get("title"), str)
            and ref["title"]
            and isinstance(owner_text, str)
            and FILE_QUESTION.match(owner_text.strip())
        ):
            return None
    identity = _identity(ids, body)
    if identity is None:
        return None
    if media:
        identity["partial"] = media
    return [text], identity


def unresolved_pair(items, mid):
    """Only signal a local miss for a card and an explicitly quoted file question."""
    if len(items) != 2:
        return None
    card, text = items if items[0].get("type") == 4 else items[::-1]
    if (
        not single_document(card, mid)
        or card.get("ref_msg") is not None
        or card["file_item"].get("media") not in (None, {})
    ):
        return None
    quote = unpack_quote(text)
    if quote is None or quote[1] is None:
        return None
    body = text.get("text_item")
    question = body.get("text") if isinstance(body, dict) else None
    if isinstance(question, str) and FILE_QUESTION.match(question.strip()):
        return quote[0]
    return None


def resolve(pending, lookup, now, sent_ms, lifetime):
    """Resolve every supplied ID uniquely to the same unexpired pending index."""
    if not lookup["ids"]:
        return None
    found = None
    for key in lookup["ids"]:
        matches = [doc for doc in pending.get("documents", []) if key in doc["ids"]]
        if len(matches) != 1 or (found is not None and found != matches[0]):
            return None
        found = matches[0]
    if found["until"] <= now:
        return None
    if sent_ms and found.get("sent_ms") and not 0 <= sent_ms - found["sent_ms"] <= lifetime * 1000:
        return None
    if _conflicting_content(lookup, found):
        return None
    if any(lookup[k] is not None and lookup[k] != found[k] for k in ("name", "size")):
        return None
    return pending["refs"][found["index"]]


def quoted_document(store, account, target, msg):
    pending = store.get(attachments.KEY)
    now = storage.now()
    if (
        not pending
        or pending["binding"] != attachments.binding_for(target, account)
        or pending["until"] <= now
    ):
        return None
    ref = resolve(pending, msg["file_lookup"], now, msg.get("sent_ms"), attachments.LIFETIME)
    if not ref or "upload" in ref or not attachments.is_recoverable(ref):
        return None
    if not weixin_media.matches_file_hint(msg["file_lookup"].get("partial", {}), ref):
        return None
    return ref
