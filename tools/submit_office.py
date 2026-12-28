"""Paired workspace sender. Only a new per-turn file in a fixed private folder is accepted."""

import os
import re
import secrets
import signal
import stat
import sys
import time
import urllib.request
from hashlib import sha256
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

if __package__:
    from gateway.result_formats import SMALL_FILE, file_limit, file_name, plausible_file
else:
    # The paired helper runs with -I, beside the installed copy of the allowlist.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from result_formats import SMALL_FILE, file_limit, file_name, plausible_file

ROOT = Path(__file__).resolve().parent
BASE = Path("/workspace")
ORIGIN = ""  # Pinned at installation by pair_av.py
LIMIT = SMALL_FILE
BATCH = re.compile(r"[a-f0-9]{32}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError


def locked(st, *, directory=False):
    if (
        st.st_uid != os.geteuid()
        or st.st_mode & 0o077
        or not (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode)
        or (not directory and st.st_nlink != 1)
    ):
        raise ValueError


def read_office(batch):
    if not BATCH.fullmatch(batch):
        raise ValueError
    # Resolve the directory and the single leaf relative to stable file descriptors.
    fd = os.open(BASE / ("bd-office-" + batch), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        locked(info, directory=True)
        if not 0 <= time.time() - info.st_ctime <= 600:
            raise ValueError
        with os.scandir(fd) as entries:
            name = next(entries).name
            if next(entries, None) is not None or not file_name(name):
                raise ValueError
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
        before = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError
        with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
            st = os.fstat(stream.fileno())
            # Generated files may use ordinary 0644 bits inside an owner-only directory.
            if (
                not os.path.samestat(before, st)
                or not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.geteuid()
                or st.st_nlink != 1
                or st.st_mode & (0o022 | 0o111 | 0o7000)
                or not 0 < st.st_size <= file_limit(name)
                or not 0 <= time.time() - st.st_mtime <= 600
            ):
                raise ValueError
            raw = stream.read(st.st_size + 1)
            after = os.fstat(stream.fileno())
            if (
                len(raw) != st.st_size
                or not plausible_file(name, raw)
                or after.st_ctime_ns != st.st_ctime_ns
                or os.fstat(fd).st_ctime_ns != info.st_ctime_ns
            ):
                raise ValueError
            return name, raw
    finally:
        os.close(fd)


def request(batch):
    if not ORIGIN:
        raise ValueError("Workspace helper not installed")
    if batch == "probe":
        body = b""
    else:
        name, raw = read_office(batch)
        # Sign the exact filename and payload together. Neither appears in a URL or header.
        body = name.encode("utf-8") + b"\n" + raw
    locked(ROOT.lstat(), directory=True)
    marker = ROOT / "target"
    locked(marker.lstat())
    target = sha256(os.environ["CODEX_THREAD_ID"].lower().encode()).hexdigest()
    if target != marker.read_text():
        raise ValueError
    signing = ROOT / "signing.key"
    locked(signing.lstat())
    key = Ed25519PrivateKey.from_private_bytes(signing.read_bytes())
    stamp, nonce = int(time.time()), secrets.token_hex(16)
    digest = sha256(body).hexdigest()
    message = f"BDOFFICE1 POST /av/office {target} {batch} {stamp} {nonce} {len(body)} {digest}"
    signature = key.sign(message.encode()).hex()
    return urllib.request.Request(
        ORIGIN + "/av/office",
        method="POST",
        data=body,
        headers={
            "X-BD-Office": f"{batch}.{stamp}.{nonce}.{digest}.{signature}",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(body)),
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
        },
    )


def timeout(*_):
    raise TimeoutError


def main(args):
    if len(args) != 1:
        raise ValueError
    os.umask(0o077)
    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(85)
    try:
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(request(args[0]), timeout=80) as response:
            if response.status != 204:
                raise ValueError
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:  # noqa: BLE001 - no signing, filename, payload or transport diagnostics
        print("FAILED", flush=True)
        sys.exit(1)
    print("OK", flush=True)
