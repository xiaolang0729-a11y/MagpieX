"""Local-only command for the paired Codex workspace. Never accept URLs or filenames."""

import hashlib
import importlib.util
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parent
ORIGIN = ""  # Pinned at installation by pair_av.py
RAM = Path("/dev/shm")
PREFIX = "bd-av1-"
LIMIT = 10 * 1024 * 1024
TTL = 300
ISOLATED = {"LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"}
VALID = re.compile("[a-f0-9]{32}")


class LocalOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError


def locked(path, directory=False):
    st = path.lstat()
    if (
        not (stat.S_ISDIR if directory else stat.S_ISREG)(st.st_mode)
        or st.st_uid != os.geteuid()
        or st.st_mode & 0o077
        or not directory
        and st.st_nlink != 1
    ):
        raise ValueError
    return st


def target():
    locked(ROOT, True)
    locked(ROOT / "target")
    digest = hashlib.sha256(os.environ["CODEX_THREAD_ID"].lower().encode()).hexdigest()
    if digest != (ROOT / "target").read_text():
        raise ValueError
    return digest


def request(batch, digest):
    if not ORIGIN:
        raise ValueError("Workspace helper not installed")
    if batch != "probe" and not VALID.fullmatch(batch):
        raise ValueError
    signing = ROOT / "signing.key"
    locked(signing)
    key = Ed25519PrivateKey.from_private_bytes(signing.read_bytes())
    stamp, nonce = int(time.time()), secrets.token_hex(16)
    message = f"BDAV1 POST /av/pull {digest} {batch} {stamp} {nonce}"
    sig = key.sign(message.encode()).hex()
    return urllib.request.Request(
        ORIGIN + "/av/pull",
        method="POST",
        data=b"",
        headers={
            "X-BD-AV": f"{batch}.{stamp}.{nonce}.{sig}",
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
        },
    )


def fetch(batch, digest):
    opener = urllib.request.build_opener(LocalOnly)
    with opener.open(request(batch, digest), timeout=35) as response:
        if batch == "probe":
            if response.status != 204:
                raise ValueError
            return []
        if (
            response.status != 200
            or response.headers.get_content_type() != "application/octet-stream"
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise ValueError
        return unpack(response, batch)


def unpack(response, batch):
    line = response.readline(1024)
    if not line.endswith(b"\n"):
        raise ValueError
    identifier, manifest = json.loads(line)
    if identifier != batch or not isinstance(manifest, list) or not 1 <= len(manifest) <= 3:
        raise ValueError
    result = []
    previous = total = 0
    for num, kind, length, checksum in manifest:
        if not (
            type(num) is int
            and previous < num <= 3
            and kind in ("video", "mp3", "m4a", "wav")
            and type(length) is int
            and 0 < length <= LIMIT
            and total + length <= 2 * LIMIT
        ):
            raise ValueError
        data = response.read(length)
        if len(data) != length or hashlib.sha256(data).hexdigest() != checksum:
            raise ValueError
        total += length
        previous = num
        result.append((num, kind, data))
    if response.read(1):
        raise ValueError
    return result


def normalizer():
    spec = importlib.util.spec_from_file_location("av_normalize", ROOT / "av_normalize.py")
    lib = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lib)
    return lib


def clear(folder):
    # Never follow links or recursively remove unknown files.
    locked(folder, True)
    for num in range(1, 4):
        (folder / f"{num}.mp4").unlink(missing_ok=True)
    folder.rmdir()


def reap():
    for folder in RAM.glob(PREFIX + "*"):
        if VALID.fullmatch(folder.name[len(PREFIX) :]):
            try:
                if time.time() - locked(folder, True).st_mtime >= TTL:
                    clear(folder)
            except (OSError, ValueError):
                pass


def prepare(batch, files):
    if not VALID.fullmatch(batch) or not files:
        raise ValueError
    lib = normalizer()
    folder = RAM / (PREFIX + batch)
    folder.mkdir(mode=0o700)
    result = []
    try:
        for num, kind, data in files:
            if type(num) is not int or not 1 <= num <= 3:
                raise ValueError
            dest = folder / f"{num}.mp4"
            video = lib.normalize(data, kind)
            with dest.open("xb") as output:
                output.write(video)
            result.append({"number": num, "audio_only": kind != "video", "path": str(dest)})
        # Independent short-lived cleanup, backed by next-use cleanup if a host suspends.
        subprocess.Popen(
            ["/usr/bin/python3", "-I", "-B", str(ROOT / "receive.py"), "--expire", batch],
            cwd="/",
            env=ISOLATED,
            start_new_session=True,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except BaseException:
        clear(folder)
        raise
    return result


def speech(batch):
    folder = RAM / (PREFIX + batch)
    if not VALID.fullmatch(batch) or time.time() - locked(folder, True).st_mtime >= TTL:
        raise ValueError
    lib = normalizer()
    result = []
    deadline = time.monotonic() + 95
    for number in (1, 2, 3):
        video = folder / f"{number}.mp4"
        if not video.exists():
            continue
        if not 0 < locked(video).st_size <= 16 * 1024 * 1024:
            raise ValueError
        try:
            pcm = lib.pcm(video.read_bytes())
            job = subprocess.run(
                [str(ROOT / "venv/bin/python"), "-I", "-B", str(ROOT / "asr.py")],
                input=pcm,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=max(1, min(90, deadline - time.monotonic())),
                env=ISOLATED,
                cwd="/",
            )
            result.append({"number": number, "approximate": json.loads(job.stdout)})
        except (ValueError, subprocess.SubprocessError, OSError):
            result.append({"number": number, "unavailable": True})
    if not result:
        raise ValueError
    return result


def main(args):
    os.umask(0o077)
    if args == ["--probe"]:
        fetch("probe", target())
        return {"paired": True}
    if len(args) not in (1, 2) or not VALID.fullmatch(args[-1]):
        raise ValueError
    batch = args[-1]
    if args[0] == "--expire":
        time.sleep(TTL + 2)
        reap()
        return {}
    digest = target()
    reap()
    if args[0] == "--speech":
        return speech(batch)
    if len(args) != 1:
        raise ValueError
    return prepare(batch, fetch(batch, digest))


if __name__ == "__main__":
    try:
        print(json.dumps(main(sys.argv[1:]), ensure_ascii=False))
    except Exception:  # noqa: BLE001 - do not leak local diagnostics to the conversation
        print('{"unavailable":true}')
        sys.exit(1)
