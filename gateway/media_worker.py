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


def main():
    resource.setrlimit(resource.RLIMIT_AS, (300 << 20, 300 << 20))
    resource.setrlimit(resource.RLIMIT_CPU, (18, 20))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))
    os.umask(0o077)
    restrict()
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    kind = sys.argv[1]
    if kind == "voice" and len(sys.argv) == 2:
        from gateway.native_voice import decode

        # A fixed-width sample-rate field, then bounded binary data. No URLs,
        # original filenames, caller-supplied decoder names or shell commands.
        rate = int.from_bytes(sys.stdin.buffer.read(4), "little")
        payload = sys.stdin.buffer.read((10 << 20) + 1)
        sys.stdout.buffer.write(decode(payload, rate))
        return
    if kind in ("image", "video", ".wav", ".m4a", ".mp3"):
        from gateway.visuals import extract_visual as extract
    elif kind in (".txt", ".csv", ".pdf", ".docx", ".xlsx"):
        from gateway.documents import extract_document as extract
    else:
        raise ValueError
    options = {}
    if len(sys.argv) != 2:
        if len(sys.argv) != 3 or kind != "video" or sys.argv[2] not in ("paired", "poster"):
            raise ValueError
        options["preview"] = sys.argv[2]
    payload = sys.stdin.buffer.read((10 << 20) + 1)
    try:
        text, images = extract(payload, kind, **options)
    except ValueError as error:
        # Only the adapters' fixed descriptions, never library exceptions.
        print(json.dumps({"error": str(error)}, ensure_ascii=False))
        return
    print(
        json.dumps(
            {"text": text, "images": [base64.b64encode(b).decode() for b in images]}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
