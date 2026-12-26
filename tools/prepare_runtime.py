"""Linux production entrypoint. Never recursively change ownership on a data volume."""

import os
import re
import sys
from pathlib import Path

DATA = Path("/var/data")
STATE = DATA / "gateway"
HOME = DATA / "codex-home"
CLI = "/usr/local/bin/codex"
LOGIN = [CLI, "login", "--device-auth"]
UID = GID = 10001
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def check_mount(lines):
    # os.path.ismount() misses bind mounts backed by the same filesystem.
    found = False
    for line in lines:
        left, _, right = line.partition(" - ")
        fields = left.split()
        if len(fields) < 6:
            continue
        mount = fields[4]
        if mount in (str(STATE), str(HOME)):
            raise SystemExit("Mount the single data volume at /var/data only")
        if mount == str(DATA):
            fs = right.split()
            if found or "rw" not in fields[5].split(",") or not fs or fs[0] in ("tmpfs", "ramfs"):
                raise SystemExit("Expected one writable persistent mount at /var/data")
            found = True
    if not found:
        raise SystemExit("Missing persistent mount at /var/data")


def prepare_directories():
    parent = os.open(DATA, DIRECTORY)
    try:
        for path in (STATE, HOME):
            try:
                os.mkdir(path.name, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
            child = os.open(path.name, DIRECTORY, dir_fd=parent)
            try:
                os.fchown(child, UID, GID)
                os.fchmod(child, 0o700)
            finally:
                os.close(child)
    finally:
        os.close(parent)


def command(args, env):
    if args == LOGIN:
        return LOGIN, {"HOME": str(HOME), "CODEX_HOME": str(HOME), "PATH": os.defpath, "LANG": "C.UTF-8"}
    if args != ["gateway"]:
        raise SystemExit("Unsupported production command")
    port = env.get("PORT", "3000")
    if not re.fullmatch("[1-9][0-9]{0,4}", port) or int(port) > 65535:
        raise SystemExit("Invalid PORT")
    gateway = [
        "/usr/local/bin/python",
        "-I",
        "-B",
        "-u",
        "-m",
        "uvicorn",
        "gateway.app:create_app",
        "--factory",
        "--app-dir",
        "/app",
        "--host",
        "0.0.0.0",
        "--port",
        port,
        "--workers",
        "1",
        "--no-access-log",
    ]
    return gateway, dict(
        env,
        GATEWAY_PRODUCTION="1",
        GATEWAY_VOLUME_ROOT=str(DATA),
        STATE_DIR=str(STATE),
        CODEX_CLOUD_HOME=str(HOME),
        CODEX_HOME=str(HOME),
        CODEX_CLOUD_BIN=CLI,
        HOME=str(HOME),
    )


def main():
    argv, env = command(sys.argv[1:], os.environ)
    os.umask(0o077)
    with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as mounts:
        check_mount(mounts)
    prepare_directories()
    os.setgroups([])
    os.setgid(GID)
    os.setuid(UID)
    if not all(os.access(path, os.R_OK | os.W_OK | os.X_OK) for path in (HOME, STATE)):
        raise SystemExit("Data directories inaccessible for gateway")
    os.execve(argv[0], argv, env)


if __name__ == "__main__":
    main()
