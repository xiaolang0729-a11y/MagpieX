"""Claim one current turn from the gateway pinned by the workspace installer."""

import importlib.util
import json
import os
import re
import secrets
import signal
import stat
import sys
import time
import tty
import urllib.request
from hashlib import sha256
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent
ORIGIN = ""  # Pinned at installation by pair_av.py
PREFIX = "【微信】"
HANDLE = re.compile(r"[0-9a-f]{32}")
MEDIA = {"mp3", "wav", "m4a", "video"}
FORMATS = MEDIA | {"pdf", "txt", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "csv", "image"}
# Allow JSON strings to represent a single code point as two escaped UTF-16 units.
INPUT_LIMIT = 12 * (4000 + len(PREFIX)) + 3
REPLY_LIMIT = 12 * 32_000 + 4096


class PinnedOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError


def _checked_path(name=None):
    path = ROOT if name is None else ROOT / name
    info = path.lstat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError
    if name is None:
        if not stat.S_ISDIR(info.st_mode) or path.resolve() != path:
            raise ValueError
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    return path


def _pairing():
    if not ORIGIN:
        raise ValueError("Workspace helper not installed")
    _checked_path()
    target = sha256(os.environ["CODEX_THREAD_ID"].lower().encode("ascii")).hexdigest()
    if _checked_path("origin").read_bytes() != ORIGIN.encode("ascii"):
        raise ValueError
    if _checked_path("target").read_bytes() != target.encode("ascii"):
        raise ValueError
    key = Ed25519PrivateKey.from_private_bytes(_checked_path("signing.key").read_bytes())
    return target, key


def _load_guide():
    # This file is installed alongside the client. The server supplies no code or paths.
    spec = importlib.util.spec_from_file_location("turn_guide", _checked_path("turn_guide.py"))
    if not spec or not spec.loader:
        raise ValueError
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.local_guide


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _post(opener, target, key, action, digest, token):
    endpoint = ORIGIN + "/av/turn"
    stamp = int(time.time())
    message = f"MagpieX-Turn/1 POST {endpoint} {target} {action} {stamp} {token} {digest}"
    signature = key.sign(message.encode("ascii")).hex()
    request = urllib.request.Request(
        endpoint,
        data=b"",
        method="POST",
        headers={
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
            "Content-Length": "0",
            "X-MagpieX-Turn": f"{action}.{stamp}.{token}.{digest}.{signature}",
        },
    )
    with opener.open(request, timeout=20) as reply:
        if action == "probe":
            if reply.status != 204:
                raise ValueError
            return None
        if (
            reply.status != 200
            or reply.headers.get_content_type() != "application/json"
            or reply.headers.get("Content-Encoding", "identity").lower() != "identity"
        ):
            raise ValueError
        limit = 128 if action == "open" else REPLY_LIMIT
        body = reply.read(limit + 1)
        if len(body) > limit:
            raise ValueError
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(obj, dict) or not obj:
            raise ValueError
        return obj


def _handle(value):
    if not isinstance(value, str) or not HANDLE.fullmatch(value):
        raise ValueError
    return value


def _attachments(items, voice, has_media):
    if not isinstance(items, list) or len(items) > 3:
        raise ValueError
    images = characters = 0
    media = spoken = False
    fields = {"number", "format", "content", "image_numbers"}
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict) or item.keys() not in (fields, fields | {"native_voice"}):
            raise ValueError
        kind = item["format"]
        if not isinstance(kind, str) or kind not in FORMATS:
            raise ValueError
        if type(item["number"]) is not int or item["number"] != i or not isinstance(item["content"], str):
            raise ValueError
        numbers = item["image_numbers"]
        if not isinstance(numbers, list) or images + len(numbers) > 10:
            raise ValueError
        for index in numbers:
            images += 1
            if type(index) is not int or index != images:
                raise ValueError
        characters += len(item["content"])
        item["content"].encode("utf-8")
        if "native_voice" in item:
            if item["native_voice"] is not True or i != len(items) or kind != "wav" or numbers:
                raise ValueError
            spoken = True
        media |= kind in MEDIA
    if characters > 32_000 or voice != spoken or has_media != media:
        raise ValueError
    return items


def fetch(visible):
    """Only send a digest of the full displayed text. A probe consumes no turn."""
    if visible is not None and (
        not isinstance(visible, str) or not visible.startswith(PREFIX) or len(visible) > len(PREFIX) + 4000
    ):
        raise ValueError
    target, key = _pairing()
    guide = _load_guide()
    opener = urllib.request.build_opener(PinnedOnly)
    nonce = secrets.token_hex(16)
    if visible is None:
        _post(opener, target, key, "probe", "-", nonce)
        return "OK"

    digest = sha256(visible.encode("utf-8")).hexdigest()
    opened = _post(opener, target, key, "open", digest, nonce)
    if opened.keys() != {"ticket"}:
        raise ValueError
    data = _post(opener, target, key, "read", digest, _handle(opened["ticket"]))
    voice = visible == PREFIX
    if data.keys() != {"task", "av", "voice", "attachments"} or data["voice"] is not voice:
        raise ValueError
    av = None if data["av"] is None else _handle(data["av"])
    items = _attachments(data["attachments"], voice, av is not None)
    local = guide(_handle(data["task"]), av=av, voice=voice, media=bool(items))
    # Keep the fixed local guide separate from untrusted content in the terminal output.
    result = json.dumps({"guide": local, "attachments": items}, ensure_ascii=False, separators=(",", ":"))
    return result.translate(
        {n: f"\\u{n:04x}" for n in (0x85, 0x2028, 0x2029, *range(0x202A, 0x202F), *range(0x2066, 0x206A))}
    )


def timeout(*_):
    raise TimeoutError


def main(args):
    if args not in ([], ["--probe"]):
        raise ValueError
    os.umask(0o077)
    signal.signal(signal.SIGALRM, timeout)
    try:
        visible = None
        if not args:
            if not sys.stdin.isatty():
                raise ValueError
            tty.setraw(sys.stdin.fileno())
            signal.alarm(60)
            print("READY", flush=True)
            line = sys.stdin.buffer.readline(INPUT_LIMIT + 1)
            if len(line) > INPUT_LIMIT or not line.endswith(b"\n"):
                raise ValueError
            visible = json.loads(line.decode("utf-8"))
            if not isinstance(visible, str):
                raise ValueError
        signal.alarm(45)
        return fetch(visible)
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    try:
        result = main(sys.argv[1:])
    except Exception:  # noqa: BLE001 - never print credentials, message bodies or transport errors
        print("FAILED", flush=True)
        sys.exit(1)
    sys.stdout.buffer.write(result.encode("utf-8") + b"\n")
