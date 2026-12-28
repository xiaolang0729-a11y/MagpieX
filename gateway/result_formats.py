"""The generated-file allowlist shared by the signed sender, worker and delivery paths."""

import re

MIB = 1024 * 1024
OFFICE = frozenset({"docx", "xlsx", "pptx"})
AUDIO = frozenset({"mp3", "wav", "m4a", "aac", "flac", "ogg", "opus"})
VIDEO = frozenset({"mp4", "mov", "webm", "mkv", "avi"})
AV = AUDIO | VIDEO
MAX_FILE = 20 * MIB
SMALL_FILE = 8 * MIB
FILE_MIME = {
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "pdf": "application/pdf",
    "txt": "text/plain",
    "md": "text/markdown",
    "csv": "text/csv",
    "json": "application/json",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
    "avi": "video/x-msvideo",
}
_NAME = re.compile(r"([a-zA-Z0-9一-鿿][a-zA-Z0-9一-鿿_-]{0,47})\.([a-z0-9]{2,4})")
_RESERVED = re.compile(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", re.IGNORECASE)


def file_name(name):
    match = _NAME.fullmatch(name) if isinstance(name, str) else None
    return bool(match and match[2] in FILE_MIME and not _RESERVED.fullmatch(match[1]))


def file_limit(name):
    if not file_name(name):
        return 0
    return MAX_FILE if name.rsplit(".", 1)[1] in AV else SMALL_FILE


def plausible_file(name, raw):
    """Cheap framing checks only. All new files still require offline content validation."""
    if not isinstance(raw, (bytes, memoryview)) or not 0 < len(raw) <= file_limit(name):
        return False
    ext = name.rsplit(".", 1)[1]
    head = bytes(raw[:32])
    if ext in OFFICE:
        return head.startswith(b"PK\x03\x04")
    if ext in ("txt", "csv", "md", "json"):
        return b"\0" not in head and not head.startswith((b"MZ", b"\x7fELF", b"PK\x03\x04"))
    if ext in ("mp4", "m4a", "mov"):
        return head[4:8] == b"ftyp" or (ext == "mov" and head[4:8] in (b"wide", b"mdat", b"moov"))
    if ext in ("wav", "avi", "webp"):
        kind = {"wav": b"WAVE", "avi": b"AVI ", "webp": b"WEBP"}[ext]
        return head[:4] == b"RIFF" and head[8:12] == kind
    if ext in ("mp3", "aac"):
        return head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)
    return head.startswith(
        {
            "jpg": b"\xff\xd8\xff",
            "jpeg": b"\xff\xd8\xff",
            "png": b"\x89PNG\r\n\x1a\n",
            "gif": (b"GIF87a", b"GIF89a"),
            "pdf": b"%PDF-",
            "flac": b"fLaC",
            "ogg": b"OggS",
            "opus": b"OggS",
            "webm": b"\x1a\x45\xdf\xa3",
            "mkv": b"\x1a\x45\xdf\xa3",
        }[ext]
    )
