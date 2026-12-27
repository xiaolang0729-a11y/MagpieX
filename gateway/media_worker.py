"""Short-lived Linux parser. Only private pipes and a trusted format enum cross the boundary."""

import base64
import ctypes
import errno
import json
import os
import resource
import sys
from pathlib import Path


def restrict():
    # No network connections, other processes or executable helpers from decoders.
    # The production image verifies the presence of libseccomp at build time.
    lib = ctypes.CDLL("libseccomp.so.2")
    ctx_type = ctypes.c_void_p
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctx_type
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctx_type, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctx_type]
    lib.seccomp_release.argtypes = [ctx_type]
    ctx = lib.seccomp_init(0x7FFF0000)  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError
    try:
        blocked = (
            "socket connect bind listen accept accept4 execve execveat ptrace process_vm_readv "
            "process_vm_writev fork vfork kill pidfd_getfd io_uring_setup"
        )
        for name in blocked.split():
            nr = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
            if nr >= 0 and lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, nr, 0):
                raise RuntimeError
        if lib.seccomp_load(ctx):
            raise RuntimeError
    finally:
        lib.seccomp_release(ctx)


def _detect(payload):
    """Never infer a format by executing content or by trying arbitrary decoders."""
    if payload.startswith(b"%PDF-"):
        from gateway.documents import extract_document

        return ".pdf", extract_document(payload, ".pdf")
    if payload.startswith(b"PK\x03\x04"):
        from gateway.documents import detect_office

        return detect_office(payload)
    if (
        payload.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n"))
        or payload[:4] == b"RIFF"
        and payload[8:12] == b"WEBP"
        or payload[4:12] in (b"ftypheic", b"ftypheix", b"ftypmif1")
    ):
        from gateway.visuals import extract_visual

        return "image", extract_visual(payload, "image")
    raise ValueError("文件缺少可识别的格式信息。请带原始扩展名发送，照片也可通过「＋」→「照片」发送。")


def main():
    resource.setrlimit(resource.RLIMIT_AS, (300 << 20, 300 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (18, 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))
    os.umask(0o077)
    restrict()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from gateway.media_limits import DOCS, MAX_DOCUMENT_BYTES, MAX_FILE_BYTES

    kind = sys.argv[1]
    if kind == "voice" and len(sys.argv) == 2:
        from gateway.native_voice import decode

        # A fixed-width sample-rate field, then bounded binary data. No URLs,
        # original filenames, caller-supplied decoder names or shell commands.
        rate = int.from_bytes(sys.stdin.buffer.read(4), "little")
        payload = sys.stdin.buffer.read(MAX_FILE_BYTES + 1)
        sys.stdout.buffer.write(decode(payload, rate))
        return
    if kind in ("image", "video", ".wav", ".m4a", ".mp3"):
        from gateway.visuals import extract_visual as extract
    elif kind in DOCS:
        from gateway.documents import extract_document as extract
    elif kind != "detect":
        raise ValueError
    options = {}
    if len(sys.argv) != 2:
        if len(sys.argv) != 3 or kind != "video" or sys.argv[2] not in ("paired", "poster"):
            raise ValueError
        options["preview"] = sys.argv[2]
    limit = MAX_DOCUMENT_BYTES if kind in DOCS else MAX_FILE_BYTES
    payload = sys.stdin.buffer.read(limit + 1)
    try:
        if kind == "detect":
            if not 0 < len(payload) <= MAX_FILE_BYTES:
                raise ValueError("无法识别该文件，文件须在 10 MiB 以内。")
            kind, (text, images) = _detect(payload)
        else:
            text, images = extract(payload, kind, **options)
    except ValueError as error:
        # Only the adapters' fixed descriptions, never library exceptions.
        result = {"error": str(error)}
        if kind in ("image", "detect"):
            from gateway.visuals import ImageFailure

            if isinstance(error, ImageFailure):
                result["image_error"] = error.reason
        print(json.dumps(result, ensure_ascii=False))
        return
    result = {"text": text, "images": [base64.b64encode(b).decode() for b in images]}
    if sys.argv[1] == "detect":
        result["kind"] = kind
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
