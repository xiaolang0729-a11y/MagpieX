"""Offline setup checks. Never execute a Codex binary or contact a Docker daemon."""

import json
import os
import shutil
import stat
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
THREAD = "a0000000-0000-8000-8000-000000000001"
LOCAL = "http://127.0.0.1:3000"


def setup(tmp_path, *args):
    return subprocess.run(
        [sys.executable, ROOT / "setup_env.py", *args],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={"HOME": str(tmp_path), "PYTHONUTF8": "1", "PATH": os.defpath},
        timeout=10,
    )


def read_config(tmp_path):
    lines = (tmp_path / ".env").read_text().splitlines()
    return {name: value.strip("'") for name, value in (line.split("=", 1) for line in lines)}


@pytest.fixture
def binary(tmp_path):
    # Inert synthetic ELF header and one PT_LOAD entry, no executable payload.
    path = tmp_path / "测试 二进制"
    header = bytearray(64 + 56)
    header[:7] = b"\x7fELF\x02\x01\x01"
    struct.pack_into("<HH", header, 16, 3, 62)
    struct.pack_into("<Q", header, 32, 64)
    struct.pack_into("<HH", header, 54, 56, 1)
    struct.pack_into("<I", header, 64, 1)
    path.write_bytes(header)
    path.chmod(0o755)
    return path


def test_private_review_only_setup_does_not_overwrite_or_echo(tmp_path, binary):
    args = ["--codex-bin", binary, "--cloud-thread", THREAD.upper()]
    first = setup(tmp_path, *args)
    assert first.returncode == 0
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    cfg = read_config(tmp_path)
    assert cfg["GATEWAY_MODE"] == "live"
    assert cfg["PUBLIC_URL"] == LOCAL
    assert cfg["AGENTS"] == "codex"
    assert cfg["CODEX_HOST_BIN"] == str(binary)
    assert cfg["CODEX_CLOUD_MODE"] == "review"
    assert cfg["CODEX_CLOUD_THREAD_ID"] == THREAD
    again = setup(tmp_path, *args)
    assert again.returncode != 0
    assert read_config(tmp_path) == cfg
    for name in ("ADMIN_KEY", "DATA_KEY", "CODEX_HOST_BIN", "CODEX_CLOUD_THREAD_ID"):
        assert cfg[name] not in first.stdout + first.stderr + again.stdout + again.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--cloud-thread", THREAD],
        ["--codex-bin", "BIN"],
        ["--cloud-thread", THREAD.replace("-", ""), "--codex-bin", "BIN"],
        ["--cloud-thread", "invalid", "--codex-bin", "BIN"],
        ["--cloud-thread", THREAD, "--codex-bin", "relative"],
        ["--cloud-thread", THREAD, "--codex-bin", "BIN", "--demo"],
        ["--cloud-thread", THREAD, "--codex-bin", "BIN", "https://example.org"],
        ["--production-thread", THREAD, "--demo"],
        ["--production-thread", THREAD, "--codex-bin", "BIN"],
        ["--production-thread", THREAD, "https://example.org"],
        ["--production-thread", "bad"],
        ["--production-thread", ""],
    ],
)
def test_invalid_options_do_not_generate_credentials(tmp_path, binary, args):
    result = setup(tmp_path, *(binary if arg == "BIN" else arg for arg in args))
    assert result.returncode == 2
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize("problem", ["missing", "directory", "permissions", "script", "loader", "inject"])
def test_preflight_rejects_unsafe_mount(tmp_path, binary, problem):
    if problem == "missing":
        binary.unlink()
    elif problem == "directory":
        binary = tmp_path
    elif problem == "permissions":
        binary.chmod(0o600)
    elif problem == "script":
        binary.write_text("#!/bin/sh\ntouch unsafe\n")
    elif problem == "loader":
        content = bytearray(binary.read_bytes()) + bytearray(56)
        struct.pack_into("<H", content, 56, 2)
        struct.pack_into("<I", content, 120, 3)  # PT_INTERP
        binary.write_bytes(content)
    elif problem == "inject":
        binary = binary.rename(tmp_path / "x\nCODEX_CLOUD_MODE=auto")
    result = setup(tmp_path, "--cloud-thread", THREAD, "--codex-bin", binary)
    assert result.returncode == 2
    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "unsafe").exists()


@pytest.mark.parametrize(
    "args,mode,origin",
    [(["--demo"], "demo", LOCAL), (["https://example.org"], "live", "https://example.org")],
)
def test_legacy_setup_stays_opt_out(tmp_path, args, mode, origin):
    assert setup(tmp_path, *args).returncode == 0
    cfg = read_config(tmp_path)
    assert cfg["GATEWAY_MODE"] == mode
    assert cfg["PUBLIC_URL"] == origin
    assert cfg["AGENTS"] == "codex,research"
    assert not any(k.startswith("CODEX_") for k in cfg)


def test_production_uses_own_cli_and_does_not_disclose_target(tmp_path):
    opts = ["--production-thread", THREAD.upper()]
    result = setup(tmp_path, *opts)
    assert result.returncode == 0
    assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600
    cfg = read_config(tmp_path)
    assert cfg["CODEX_CLOUD_THREAD_ID"] == THREAD
    assert cfg["CODEX_CLOUD_MODE"] == "auto"
    assert cfg["AGENTS"] == "codex" and cfg["PUBLIC_URL"] == LOCAL
    assert "CODEX_HOST_BIN" not in cfg
    assert setup(tmp_path, *opts).returncode != 0 and read_config(tmp_path) == cfg
    for name in ("ADMIN_KEY", "DATA_KEY", "CODEX_CLOUD_THREAD_ID"):
        assert cfg[name] not in result.stdout + result.stderr


def test_compose_resolves_separate_volumes_and_secret_free_login(tmp_path, binary):
    docker = shutil.which("docker")
    if not docker:
        pytest.skip("Compose v2 is optional for offline unit tests")
    env = {"HOME": str(tmp_path), "PATH": os.defpath, "DOCKER_CONFIG": str(tmp_path / "docker-config")}
    command = [docker, "compose"]
    if subprocess.run(
        command + ["version"], check=False, cwd=tmp_path, env=env, capture_output=True, timeout=10
    ).returncode:
        pytest.skip("Compose v2 not installed")
    for filename in ("compose.yaml", "compose.cloud.yaml"):
        shutil.copyfile(ROOT / filename, tmp_path / filename)
    assert setup(tmp_path, "--cloud-thread", THREAD, "--codex-bin", binary).returncode == 0

    def render(*extra):
        result = subprocess.run(
            [*command, "-p", "offline", "-f", "compose.yaml", *extra, "config", "--format", "json"],
            check=False,
            cwd=tmp_path,
            env=env,
            capture_output=True,
            timeout=10,
        )
        assert result.returncode == 0
        return json.loads(result.stdout)["services"]

    base = render()
    assert set(base) == {"gateway"}
    assert not any(k.startswith("CODEX_") for k in base["gateway"]["environment"])
    services = render("-f", "compose.cloud.yaml", "--profile", "login")
    gateway = services["gateway"]
    login = services["codex-login"]
    assert [p["host_ip"] for p in gateway["ports"]] == ["127.0.0.1"]
    cfg = gateway["environment"]
    assert cfg["PUBLIC_URL"] == LOCAL and cfg["AGENTS"] == "codex"
    assert cfg["CODEX_CLOUD_MODE"] == "review"
    assert cfg["CODEX_CLOUD_THREAD_ID"] == THREAD
    assert cfg["CODEX_HOME"] == cfg["CODEX_CLOUD_HOME"] == "/app/codex-home"
    assert cfg["CODEX_CLOUD_BIN"] == "/usr/local/bin/codex"
    assert login["profiles"] == ["login"]
    assert login["logging"]["driver"] == "none"
    assert login["command"] == [cfg["CODEX_CLOUD_BIN"], "login", "--device-auth"]
    assert login["environment"] == {"HOME": cfg["CODEX_HOME"], "CODEX_HOME": cfg["CODEX_HOME"]}
    assert not login.get("ports")
    for service in (gateway, login):
        assert service["read_only"]
        mounts = {v["target"]: v for v in service["volumes"]}
        assert len(mounts) == (3 if service is gateway else 2)
        assert mounts[cfg["CODEX_HOME"]]["source"] == "codex_home"
        cli = mounts[cfg["CODEX_CLOUD_BIN"]]
        assert cli["type"] == "bind" and cli["read_only"] and cli["source"] == str(binary)
        assert not cli.get("bind", {}).get("create_host_path", False)
        if service is gateway:
            assert mounts["/app/state"]["source"] == "gateway_state"
