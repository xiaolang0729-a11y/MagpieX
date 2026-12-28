"""Group short-lived, encrypted Weixin attachment references with the owner's next question."""

import logging
import re
from pathlib import PurePosixPath

from . import store as storage
from .media_limits import DOCS, MAX_DOCUMENT_BYTES, MAX_FILE_BYTES

MAX_FILES = 3
MAX_BATCH_BYTES = 20 * 1024 * 1024
MAX_CHARS = 32_000
MAX_JPEGS = 10
MAX_IMAGE_BYTES = 2400 * 1024
LIFETIME = 300
KEY = "pending_media"
IMAGES = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
_DIAG = logging.getLogger("uvicorn.error.magpiex_media")
AUDIO = {".m4a", ".mp3", ".wav"}
MOVIES = {".mp4", ".mov"}
CANCEL = {"/cancel", "取消附件", "取消本组附件"}
NUMBERED_RETRY = re.compile(
    r"继续处理\s*第\s*[一二三123１２３]\s*(?:件|份|个)(?:附件|文件|文档)?[。！？!?]?"
)
UNSUPPORTED = (
    "暂不支持该格式。请发 JPG、PNG、WebP、HEIC、HEIF、PDF、DOC/DOCX、XLS/XLSX、PPT/PPTX、CSV、TXT、"
    "MP4/MOV 短视频或 MP3/M4A/WAV 音频。"
)
NO_SPEECH = "微信没有提供这条语音的转写。请在微信里转成文字后发送。"
TOO_MANY = f"每组最多 {MAX_FILES} 个附件。这组未处理，请分组重发。"
MISSING = "上一组附件已超时或无法使用，请重发附件和问题。"


def format_for(ref):
    kind = ref["kind"]
    if kind == "voice" and ref.get("native_voice") is True:
        return "voice"
    if kind != "file":
        return kind if kind in ("image", "video") else None
    name = ref.get("name", "")
    if not isinstance(name, str):
        return None
    suffix = PurePosixPath(name.rstrip()).suffix.lower()
    # Generic containers never qualify for the larger document allowance.
    # The worker is selected only after validating a known signature.
    if ("." not in name or suffix in (".bin", ".dat")) and "upload" not in ref:
        return "detect"
    if suffix in IMAGES:
        return "image"
    if suffix in MOVIES:
        return "video"
    return suffix if suffix in DOCS | AUDIO else None


def is_recoverable(ref):
    """Only explicitly typed document and photo files can be matched to a card."""
    kind = format_for(ref)
    return ref.get("kind") == "file" and (kind in DOCS or kind == "image")


def file_limit(ref):
    """Only a recognized document receives the extended inbound size allowance."""
    if ref.get("kind") == "file" and isinstance(ref.get("name"), str) and format_for(ref) in DOCS:
        return MAX_DOCUMENT_BYTES
    return MAX_FILE_BYTES


def clear(store):
    pending = store.get(KEY)
    if pending:
        # Supersede an unsent receipt when another file/question arrived first.
        # Keep its source for deduplication, but discard the payload.
        store.db.execute(
            "UPDATE cloud_jobs SET data=NULL,state='superseded' WHERE source=? AND state='ready'",
            (pending["source"],),
        )
    store.db.execute("DELETE FROM config WHERE k=?", (KEY,))


def expire(store):
    pending = store.get(KEY)
    if pending and pending["until"] <= storage.now():
        clear(store)


def snapshot(store):
    pending = store.get(KEY)
    if pending and pending["until"] > storage.now():
        return {"count": len(pending["refs"]), "until": pending["until"]}
    return {"count": 0, "until": 0}


def binding_for(target, account):
    return storage.digest("\n".join([target, account["user_id"], account["bot_id"]]))


def kind_label(ref):
    """Use only known output labels. Never display a filename or arbitrary extension."""
    fmt = format_for(ref)
    if fmt in DOCS | AUDIO:
        return fmt[1:].upper()
    return {"image": "图片", "video": "视频", "voice": "语音", "detect": "待识别文件"}.get(fmt, "文件")


def inventory(refs):
    return "、".join(f"{n} {kind_label(ref)}" for n, ref in enumerate(refs, 1))


def partial_notice(batch, *, can_upload=False):
    refs = batch["refs"]
    extra = "可补发缺件。" if len(refs) < MAX_FILES else "已满 3 件。"
    if can_upload and len(refs) < MAX_FILES and not any("upload" in r for r in refs):
        extra += "也可发「补传文件」补一份文档。"
    return (
        "处理记录（以当前清单为准）\n"
        + "\n".join(batch["issues"])
        + f"\n已保留 {len(refs)} 件的登记信息，未提交。\n当前清单：{inventory(refs)}\n{extra}"
        + "请在 5 分钟有效期内核对清单，发「仅处理已收 总结内容」（可替换问题），"
        "或发「继续处理」再提问。发「取消附件」可放弃。"
    )


def _receipt(store, batch, native_voice, can_upload):
    store.put(KEY, batch)
    refs = batch["refs"]
    if batch.get("issues"):
        _DIAG.info("magpiex_media stage=admission reason=waiting_choice count=%d", len(refs))
        return [], partial_notice(batch, can_upload=can_upload)
    _DIAG.info("magpiex_media stage=admission reason=waiting_question count=%d", len(refs))
    question = "文字或一条 60 秒内的语音" if native_voice and len(refs) < MAX_FILES else "文字"
    hint = ""
    if len(refs) == 1 and refs[0]["kind"] == "file":
        kind = format_for(refs[0])
        if kind == "detect":
            hint = "文件缺少明确后缀，下载后将尝试识别图片或文档。"
        elif kind == "image":
            hint = "将按图片处理。"
    return [], (
        f"已收到 {len(refs)} 个附件的信息（最多 {MAX_FILES} 个），提问后才下载。{hint}\n"
        f"已登记：{inventory(refs)}\n"
        f"请在最后一个附件发出后 5 分钟内用{question}提问。发「取消附件」可取消。"
    )


def associate(store, account, target, msg, text, blocked, source, *, native_voice=False, can_upload=False):
    """Keep usable references, but never infer consent to a partial comparison."""
    now = storage.now()
    pending = store.get(KEY)
    binding = binding_for(target, account)
    if pending:
        clear(store)
        if pending["binding"] != binding or pending["until"] <= now:
            pending = None
        elif msg.get("sent_ms") and pending.get("sent_ms"):
            delta = msg["sent_ms"] - pending["sent_ms"]
            if not 0 <= delta <= LIFETIME * 1000:
                pending = None
                if text and not blocked and not msg.get("attachments"):
                    return [], MISSING
    if text in CANCEL or (pending and text == "取消"):
        return [], "已取消这组附件，未转交 Codex。" if pending else "当前没有待处理的附件。"
    if blocked:
        return [], blocked
    if msg.get("quoted_file"):
        pending = None
    existing = pending["refs"] if pending else []
    issues = list(pending.get("issues", [])) if pending else []
    incoming = msg.get("attachments", [])
    plain = not (
        incoming or msg.get("media_error") or msg.get("voice_transcript") or msg.get("quoted_file")
    )
    if plain and (text == "仅处理已收" or text.startswith("仅处理已收 ")):
        if not existing:
            return [], MISSING
        if text != "仅处理已收":
            return existing, None
    if existing and plain and text in ("仅处理已收", "继续处理"):
        batch = {**pending, "source": source}
        batch.pop("issues", None)
        return _receipt(store, batch, native_voice, can_upload)
    if existing and issues and plain and NUMBERED_RETRY.fullmatch(text):
        # After a failure the same number can now refer to a different attachment.
        store.put(KEY, {**pending, "source": source})
        _DIAG.info("magpiex_media stage=admission reason=waiting_choice count=%d", len(existing))
        retry = "若仍缺件，请补发。" if len(existing) < MAX_FILES else ""
        return [], (
            f"当前清单：{inventory(existing)}\n"
            "只保留了清单中的附件登记信息，编号可能已变，不能按原编号重试。本次未下载或提交。\n"
            f"{retry}若清单已齐或只处理已收附件，请发「仅处理已收 总结内容」（可替换问题）。"
        )

    if msg.get("prior_card") and not pending:
        issues.append("此前一件缺少附件下载信息，未取得原件。")
    if len(incoming) > MAX_FILES:
        if not existing:
            return [], TOO_MANY
        issues.append("本条附件超过 3 件，均未加入。")
        incoming = []
    if msg.get("media_error"):
        incoming = msg.get("usable_refs", [])
        if not existing and not incoming:
            return [], msg["media_error"]
        issues.extend(msg.get("omissions") or [f"第 {len(existing) + 1} 件未加入。{msg['media_error']}"])
    if any(ref["kind"] == "voice" for ref in incoming):
        if not native_voice or not msg.get("native_voice") or not text or len(incoming) != 1:
            if not existing:
                return [], NO_SPEECH
            issues.append(NO_SPEECH)
            incoming = []
        elif issues or len(existing) == MAX_FILES:
            issues.append("语音未加入，请用文字确认。")
            incoming = []

    refs = existing.copy()
    for n, ref in enumerate(incoming, len(existing) + 1):
        if not format_for(ref):
            _DIAG.warning("magpiex_media stage=admission reason=unsupported_format")
            issues.append(f"第 {n} 件未加入。{UNSUPPORTED}")
        elif len(refs) == MAX_FILES:
            issues.append(f"第 {n} 件未加入，每组最多 3 件。")
        else:
            refs.append(ref)
    if not refs:
        return [], issues[-1] if issues else None
    if text and not issues:
        return refs, None
    added = len(refs) > len(existing)
    until = now + LIFETIME if added else pending["until"]
    batch = {
        "source": source,
        "binding": binding,
        "group": pending.get("group", pending["source"]) if pending else source,
        "refs": refs,
        "until": until,
        "sent_ms": msg.get("sent_ms") if added else pending.get("sent_ms"),
    }
    if issues:
        if msg.get("card_completed") and added:
            issues.append("微信已补齐一件，已登记在清单末尾。")
        batch["issues"] = issues[-MAX_FILES:]
    documents = list(pending.get("documents", [])) if pending else []
    identity = msg.get("document_identity")
    if identity and added and len(incoming) == 1 and is_recoverable(refs[-1]):
        documents.append(
            {**identity, "index": len(refs) - 1, "until": until, "sent_ms": msg.get("sent_ms")}
        )
    if documents:
        batch["documents"] = documents
    return _receipt(store, batch, native_voice, can_upload)


def label_for_review(refs):
    # Never render untrusted filenames, ticket URLs or other metadata.
    types = ["待识别文件" if fmt == "detect" else fmt or "?" for fmt in map(format_for, refs)]
    return "〔附件 " + "、".join(t.strip(".").upper() for t in types) + "〕" if types else ""
