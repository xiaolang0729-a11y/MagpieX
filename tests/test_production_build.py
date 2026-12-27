"""Exercise the production entrypoint without a daemon, network, credentials or root."""

import io
import os
import stat
from pathlib import Path

import pytest

from tools import prepare_runtime as runtime

ROOT = Path(__file__).resolve().parents[1]
MOUNT = "524 419 0:52 /volumes/test /var/data rw,relatime - overlay overlay rw"
TOP = "419 234 0:52 / / rw,relatime - overlay overlay rw"


def test_mountinfo_accepts_docker_named_volume_and_separate_disk():
    # Named volumes can use the same filesystem as /. ismount alone can miss them.
    runtime.check_mount([TOP, MOUNT])
    runtime.check_mount([TOP, "15 2 8:16 / /var/data rw - ext4 /dev/sdb rw"])


@pytest.mark.parametrize(
    "mounts",
    [
        [],
        [TOP],
        [MOUNT.replace("/var/data", "/var/data-other")],
        [MOUNT.replace("rw,", "ro,")],
        [MOUNT.replace("overlay", "tmpfs")],
        [MOUNT.replace("overlay", "ramfs")],
        [MOUNT, MOUNT],
        [MOUNT, MOUNT.replace("/var/data", "/var/data/codex-home")],
        [MOUNT, MOUNT.replace("/var/data", "/var/data/gateway")],
    ],
)
def test_requires_a_single_writable_persistent_mount(mounts):
    with pytest.raises(SystemExit):
        runtime.check_mount(mounts)


@pytest.fixture
def data(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir(mode=0o755)
    monkeypatch.setattr(runtime, "DATA", root)
    monkeypatch.setattr(runtime, "STATE", root / "gateway")
    monkeypatch.setattr(runtime, "HOME", root / "codex-home")
    changed = []

    def chown(fd, uid, gid):
        assert (uid, gid) == (10001, 10001)
        changed.append(os.fstat(fd).st_ino)

    monkeypatch.setattr(os, "fchown", chown)
    return root, changed


def test_only_two_directories_are_prepared(data):
    root, changed = data
    other = root / "other"
    other.mkdir()
    runtime.STATE.mkdir()
    sentinel = runtime.STATE / "file"
    sentinel.write_text("unchanged")
    before = [p.stat().st_mode for p in (root, other, sentinel)]
    for _ in range(2):
        changed.clear()
        runtime.prepare_directories()
        assert changed == [runtime.STATE.stat().st_ino, runtime.HOME.stat().st_ino]
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o700 for path in (runtime.STATE, runtime.HOME))
        assert before == [p.stat().st_mode for p in (root, other, sentinel)]
        assert sentinel.read_text() == "unchanged"


def test_never_follows_a_child_symlink(data, tmp_path):
    _, changed = data
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    runtime.STATE.symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        runtime.prepare_directories()
    assert changed == []


@pytest.mark.parametrize("port", ["", "0", "65536", " 80", "3.5", "3000 --reload"])
def test_reject_bad_port(port):
    with pytest.raises(SystemExit):
        runtime.command(["gateway"], {"PORT": port})


@pytest.mark.parametrize("port", [None, "10000"])
def test_gateway_paths_and_single_process(port):
    source = {"STATE_DIR": "/tmp", "GATEWAY_PRODUCTION": "0", "CODEX_CLOUD_BIN": "untrusted"}
    if port:
        source["PORT"] = port
    argv, env = runtime.command(["gateway"], source)
    assert argv[0] == "/usr/local/bin/python" and "gateway.app:create_app" in argv
    assert argv[argv.index("--port") + 1] == (port or "3000")
    assert argv[argv.index("--workers") + 1] == "1" and "--no-access-log" in argv
    assert env["GATEWAY_PRODUCTION"] == "1" and env["GATEWAY_VOLUME_ROOT"] == "/var/data"
    assert env["STATE_DIR"] == "/var/data/gateway"
    assert env["CODEX_CLOUD_HOME"] == env["CODEX_HOME"] == "/var/data/codex-home"
    assert env["CODEX_CLOUD_BIN"] == "/usr/local/bin/codex"


def test_login_never_inherits_gateway_secrets_or_runs_other_commands():
    args = ["/usr/local/bin/codex", "login", "--device-auth"]
    argv, env = runtime.command(args, {"ADMIN_KEY": "test", "DATA_KEY": "test", "OPENAI_API_KEY": "test"})
    assert argv == args and set(env) == {"HOME", "CODEX_HOME", "LANG", "PATH"}
    assert env["HOME"] == env["CODEX_HOME"] == "/var/data/codex-home"
    for invalid in (["/bin/sh"], ["gateway", "--reload"], args + ["--help"]):
        with pytest.raises(SystemExit):
            runtime.command(invalid, {})


def test_exec_after_permanent_privilege_drop(monkeypatch):
    calls = []
    monkeypatch.setattr(runtime.sys, "argv", ["entrypoint", "gateway"])
    monkeypatch.setattr(runtime, "open", lambda *a, **kw: io.StringIO(MOUNT), raising=False)
    monkeypatch.setattr(runtime, "prepare_directories", lambda: calls.append("directories"))
    monkeypatch.setattr(runtime.os, "environ", {})
    monkeypatch.setattr(runtime.os, "access", lambda *_: True)
    monkeypatch.setattr(runtime.os, "umask", lambda mask: calls.append(mask))
    monkeypatch.setattr(runtime.os, "setgroups", lambda groups: calls.append(groups))
    monkeypatch.setattr(runtime.os, "setgid", lambda gid: calls.append(("gid", gid)))
    monkeypatch.setattr(runtime.os, "setuid", lambda uid: calls.append(("uid", uid)))
    monkeypatch.setattr(runtime.os, "execve", lambda path, *_: calls.append(path))
    runtime.main()
    assert calls == [0o077, "directories", [], ("gid", 10001), ("uid", 10001), "/usr/local/bin/python"]


def test_codex_package_is_pinned_before_extraction_and_no_broad_copy():
    text = (ROOT / "Dockerfile.production").read_text()
    assert "https://registry.npmjs.org/@openai/codex/-/codex-0.180.0-linux-x64.tgz" in text
    assert (
        "sha512-J4NDVus5omTCK+onN+a8KFUcXmP2ddc3FB/FPikrGQfIU5eJyMZ/5gu5bvp49+9pbbvx2YwO6VDMqmT+arcyQg=="
        in text
    )
    assert text.index("!= integrity") < text.index("tarfile.open")
    assert "package/vendor/x86_64-unknown-linux-musl/bin/codex" in text
    assert not any(line.startswith(("VOLUME ", "ADD ", "COPY . ")) for line in text.splitlines())
    assert (ROOT / ".dockerignore").read_text().splitlines()[1] == "**"


def test_paired_upload_assets_survive_the_container_allowlist():
    build = (ROOT / "Dockerfile.production").read_text()
    rules = (ROOT / ".dockerignore").read_text().splitlines()
    for filename in ("attach.html", "attach.js", "attach.css"):
        assert (ROOT / "gateway" / "static" / filename).is_file()
        assert f"!gateway/static/{filename}" in rules
        assert f"/src/static/{filename}" in build
