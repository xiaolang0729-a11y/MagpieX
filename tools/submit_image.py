"""Send one in-memory generated image to the paired gateway. No path or URL arguments."""

import base64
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
LIMIT = 10 * 1024 * 1024
MAX_ENCODED = ((LIMIT + 2) // 3) * 4
BATCH = re.compile(r"[a-f0-9]{32}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError


def locked(path, *, directory=False):
    st = path.lstat()
    if (
        st.st_uid != os.geteuid()
        or st.st_mode & 0o077
        or not (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode)
        or (not directory and st.st_nlink != 1)
    ):
        raise ValueError


def target():
    locked(ROOT, directory=True)
    marker = ROOT / "target"
    locked(marker)
    digest = sha256(os.environ["CODEX_THREAD_ID"].lower().encode()).hexdigest()
    if digest != marker.read_text():
        raise ValueError
    return digest


def request(batch, image):
    if not ORIGIN:
        raise ValueError("Workspace helper not installed")
    if batch == "probe":
        if image:
            raise ValueError
    elif not BATCH.fullmatch(batch) or not 0 < len(image) <= LIMIT:
        raise ValueError
    session = target()
    signing = ROOT / "signing.key"
    locked(signing)
    key = Ed25519PrivateKey.from_private_bytes(signing.read_bytes())
    stamp, nonce = int(time.time()), secrets.token_hex(16)
    digest = sha256(image).hexdigest()
    payload = f"BDIMAGE1 POST /av/result {session} {batch} {stamp} {nonce} {len(image)} {digest}"
    signature = key.sign(payload.encode()).hex()
    return urllib.request.Request(
        ORIGIN + "/av/result",
        method="POST",
        data=image,
        headers={
            "X-BD-Image": f"{batch}.{stamp}.{nonce}.{digest}.{signature}",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(image)),
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
        },
    )


def read_image(stream):
    line = stream.readline(10)
    if not re.fullmatch(rb"[1-9][0-9]{0,7}\n", line):
        raise ValueError
    size = int(line)
    if size > MAX_ENCODED or size % 4:
        raise ValueError
    encoded = stream.read(size)
    if len(encoded) != size:
        raise ValueError
    image = base64.b64decode(encoded, validate=True)
    if not 0 < len(image) <= LIMIT:
        raise ValueError
    if not (
        image.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"))
        or image.startswith(b"RIFF")
        and image[8:12] == b"WEBP"
    ):
        raise ValueError
    return image


def timeout(*_):
    raise TimeoutError


def main(args):
    if len(args) != 1 or not (args[0] == "probe" or BATCH.fullmatch(args[0])):
        raise ValueError
    os.umask(0o077)
    signal.signal(signal.SIGALRM, timeout)
    batch = args[0]
    image = b""
    if batch != "probe":
        if not sys.stdin.isatty():
            raise ValueError
        # Dedicated PTY only. Never echo the encoded private image, even on error.
        tty.setraw(sys.stdin.fileno())
        signal.alarm(120)
        print("READY", flush=True)
        image = read_image(sys.stdin.buffer)
    signal.alarm(45)
    try:
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(request(batch, image), timeout=40) as response:
            if response.status != 204:
                raise ValueError
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:  # noqa: BLE001 - no local diagnostics, credentials, bytes or identifiers in the output
        print("FAILED", flush=True)
        sys.exit(1)
    print("OK", flush=True)
