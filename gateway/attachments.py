"""Group short-lived, encrypted Weixin attachment references with the owner's next question."""

import re
import unicodedata
from pathlib import PurePosixPath

from . import store as storage
from .policy import SECRET

MAX_FILES = 3
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_BATCH_BYTES = 20 * 1024 * 1024
MAX_CHARS = 32_000
MAX_JPEGS = 10
MAX_IMAGE_BYTES = 2400 * 1024
LIFETIME = 300
KEY = "pending_media"
DOCS = {".pdf", ".docx", ".xlsx", ".csv", ".txt"}
IMAGES = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO = {".m4a", ".mp3", ".wav"}
MOVIES = {".mp4", ".mov"}
CANCEL = {"/cancel", "取消附件", "取消本组附件"}
UNSUPPORTED = (
    "暂不支持该格式。请发 JPG、PNG、WebP、PDF、DOCX、XLSX、CSV、TXT、MP4/MOV 短视频或 MP3/M4A/WAV 音频。"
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
    suffix = PurePosixPath(ref["name"]).suffix.lower()
    if suffix in IMAGES:
        return "image"
    if suffix in MOVIES:
        return "video"
    return suffix if suffix in DOCS | AUDIO else None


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


def associate(store, account, target, msg, text, blocked, source, *, native_voice=False):
    """Called once per deduplicated owner message inside the cursor transaction.

    Only an explicit user question releases files for processing. Neither filenames
    nor the text found inside a file become user commands. An invalid batch is
    discarded as a unit to avoid submitting only part of a comparison.
    """
    now = storage.now()
    pending = store.get(KEY)
    binding = storage.digest("\n".join([target, account["user_id"], account["bot_id"]]))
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
    if msg.get("media_error"):
        return [], msg["media_error"]
    refs = (pending["refs"] if pending else []) + msg.get("attachments", [])
    if not refs:
        return [], None
    if len(refs) > MAX_FILES:
        return [], TOO_MANY
    if any(ref["kind"] == "voice" for ref in refs) and (
        not native_voice
        or msg.get("native_voice") is not True
        or not text
        or len(msg.get("attachments", [])) != 1
        or format_for(refs[-1]) != "voice"
        or any(ref["kind"] == "voice" for ref in refs[:-1])
    ):
        return [], NO_SPEECH
    if any(not format_for(ref) for ref in refs):
        return [], UNSUPPORTED
    if text:
        return refs, None
    until = now + LIFETIME
    store.put(
        KEY,
        {"source": source, "binding": binding, "refs": refs, "until": until, "sent_ms": msg.get("sent_ms")},
    )
    question = "文字或一条 60 秒内的语音" if native_voice and len(refs) < MAX_FILES else "文字"
    return [], (
        f"已收到 {len(refs)} 个附件（最多 {MAX_FILES} 个）。请在最后一个附件发出后 5 分钟内用{question}提问。"
        "发「取消附件」可取消。"
    )


def label_for_review(refs):
    # Never render untrusted filenames, ticket URLs or other metadata.
    types = [format_for(r) or "?" for r in refs]
    return "〔附件 " + "、".join(t.strip(".").upper() for t in types) + "〕" if types else ""


def looks_sensitive(text):
    normalized = unicodedata.normalize("NFKC", text)
    normalized = re.sub(r"[\u200b-\u200f\ufeff]", "", normalized)
    return SECRET.search(normalized) or re.search(
        r"(?:密码|密钥|验证码|口令|设备码|授权码|私钥|password|(?:admin|data|api)[_ -]?key|"
        r"(?:access|refresh)[_ -]?token)[ \"']*[:=\t\r\n]\s*\S+",
        normalized,
        re.IGNORECASE,
    )
