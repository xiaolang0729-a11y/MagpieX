"""Install private, origin-pinned helpers. Print only the public gateway setting."""

import argparse
import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

HOME = Path("/workspace/.magpiex-av")
ROOT = Path(__file__).resolve().parents[1]
HELPERS = ("receive.py", "submit_image.py", "submit_office.py", "wechat_turn.py")
PIN = b'ORIGIN = ""  # Pinned at installation by pair_av.py'


def ensure_private(path, *, directory=False):
    info = path.lstat()
    if (
        info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or not (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode)
        or not directory
        and info.st_nlink != 1
    ):
        raise SystemExit("Unsafe workspace pairing files")


def pin_workspace(target, origin):
    HOME.mkdir(mode=0o700, exist_ok=True)
    if HOME.resolve() != HOME:
        raise SystemExit("Unsafe receiver directory")
    ensure_private(HOME, directory=True)
    thread_marker, host_marker, signing = HOME / "target", HOME / "origin", HOME / "signing.key"
    if any(HOME.iterdir()):
        for path in (thread_marker, host_marker, signing):
            if not path.exists():
                raise SystemExit("Incomplete workspace pairing. Check the private installation.")
            ensure_private(path)
        if thread_marker.read_text() != target or host_marker.read_text() != origin:
            raise SystemExit("Workspace already pinned to another thread or gateway")
        return Ed25519PrivateKey.from_private_bytes(signing.read_bytes())

    key = Ed25519PrivateKey.generate()
    for path, data in (
        (thread_marker, target.encode()),
        (host_marker, origin.encode()),
        (signing, key.private_bytes_raw()),
    ):
        with path.open("xb") as output:
            output.write(data)
    return key


def install(origin):
    # -I intentionally excludes the working directory. Import only from this checkout.
    if __package__ in (None, ""):
        sys.path.insert(0, str(ROOT))
    from gateway.av_pair import valid_origin

    if not valid_origin(origin):
        raise SystemExit("Use a lowercase HTTPS origin, e.g. https://gateway.example.org")
    thread = os.environ.get("CODEX_THREAD_ID", "").lower()
    try:
        canonical = str(UUID(thread))
    except ValueError:
        canonical = None
    if canonical != thread:
        raise SystemExit("Run in the target Codex workspace with its full CODEX_THREAD_ID")
    target = hashlib.sha256(thread.encode()).hexdigest()

    # Only the installed copies are usable. No deployment data goes into tracked source.
    # Install local dependencies before replacing their callers on upgrades.
    files = {
        name: (ROOT / "gateway" / name).read_bytes() for name in ("result_formats.py", "turn_guide.py")
    }
    for name in (*HELPERS, "av_normalize.py", "asr.py"):
        data = (ROOT / "tools" / name).read_bytes()
        if name in HELPERS:
            if data.count(PIN) != 1:
                raise SystemExit("Missing origin pin in a workspace helper")
            data = data.replace(PIN, f"ORIGIN = {origin!r}".encode())
        files[name] = data

    old_mask = os.umask(0o077)
    try:
        key = pin_workspace(target, origin)
        for name, data in files.items():
            with tempfile.NamedTemporaryFile(dir=HOME, delete=False) as output:
                output.write(data)
            os.replace(output.name, HOME / name)
    finally:
        os.umask(old_mask)
    public = key.public_key().public_bytes_raw().hex()
    print(f"MAGPIEX_AV_PAIR=v1:{target}:{public}:{origin}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="Your gateway's canonical HTTPS origin")
    install(parser.parse_args().origin)
