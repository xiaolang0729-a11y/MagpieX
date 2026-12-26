"""Onboarding only uses disposable configuration and simulated Docker commands."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

import start
from setup_env import LOCAL, write_config

THREAD = "4e20405c-32c5-4b12-ba7e-9d187a52c1a0"


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(start, "ROOT", tmp_path)
    monkeypatch.setattr(start.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(start.getpass, "getpass", lambda prompt: THREAD)
    monkeypatch.setattr(start, "check_docker", lambda: None)
    monkeypatch.setattr(start.sys, "platform", "linux")
    monkeypatch.setenv("MAGPIEX_AV_PAIR", "unrelated")
    monkeypatch.setenv("CODEX_CLOUD_THREAD_ID", "unrelated")
    invocations = []

    def docker(cmd, *, env, check):
        assert "CODEX_CLOUD_THREAD_ID" not in env and "MAGPIEX_AV_PAIR" not in env
        invocations.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(start.subprocess, "run", docker)
    return invocations


def test_demo_uses_no_live_file_or_account(session, monkeypatch):
    monkeypatch.setattr(start.sys, "argv", ["start.py"])
    start.main()
    assert not Path(".env").exists()
    assert session[0][2:6] == ["--env-file", os.devnull, "-f", "compose.demo.yaml"]
    Path(".env").write_text("not even valid")
    start.main()
    assert session[1] == session[0]


def test_connect_prompts_only_once_and_keeps_credentials_private(session, monkeypatch, capsys):
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect"])
    start.main()
    path = Path(".env")
    cfg = path.read_bytes()
    assert path.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(start.getpass, "getpass", lambda prompt: pytest.fail("repeated prompt"))
    start.main()
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect", "--stop"])
    start.main()
    assert session[0][2:6] == ["--env-file", ".env", "-f", "compose.production.yaml"]
    assert session[2][-1] == "stop"
    assert path.read_bytes() == cfg
    output = capsys.readouterr().out + repr(session)
    assert hashlib.sha256(THREAD.encode()).hexdigest()[:8] in output
    values = dict(line.split("=", 1) for line in cfg.decode().splitlines())
    for field in ("ADMIN_KEY", "DATA_KEY", "CODEX_CLOUD_THREAD_ID"):
        assert values[field] not in output


def test_invalid_thread_does_not_create_env(session, monkeypatch):
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect"])
    monkeypatch.setattr(start.getpass, "getpass", lambda prompt: "invalid-thread")
    with pytest.raises(ValueError):
        start.main()
    assert not session and not Path(".env").exists()


def test_never_adopt_demo_config_or_symlinks(session, monkeypatch):
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect"])
    write_config(LOCAL, {}, demo=True)
    path = Path(".env")
    before = path.read_bytes()
    with pytest.raises(start.SetupError):
        start.main()
    path.rename("original")
    path.symlink_to("original")
    with pytest.raises(start.SetupError):
        start.main()
    assert not session and before == Path("original").read_bytes()


def test_docker_error_is_actionable(monkeypatch):
    def missing(*a, **kw):
        raise FileNotFoundError()

    monkeypatch.setattr(start.subprocess, "run", missing)
    with pytest.raises(start.SetupError, match="Compose"):
        start.check_docker()


def test_simulator_cannot_inherit_account_settings(monkeypatch, tmp_path):
    import json
    import shutil

    root = Path(__file__).resolve().parents[1]
    if not shutil.which("docker"):
        pytest.skip("Docker Compose v2 required")
    command = ["docker", "compose"]
    if subprocess.run([*command, "version"], check=False, capture_output=True).returncode:
        pytest.skip("Docker Compose v2 required")
    shutil.copy2(root / "compose.demo.yaml", tmp_path)
    for key in ("ADMIN_KEY", "DATA_KEY", "CODEX_CLOUD_THREAD_ID", "GATEWAY_MODE", "MAGPIEX_AV_PAIR"):
        monkeypatch.setenv(key, "never-inherit")
    output = subprocess.check_output(
        [*command, "-f", "compose.demo.yaml", "config", "--format", "json"], cwd=tmp_path
    )
    assert b"never-inherit" not in output
    service = json.loads(output)["services"]["demo"]
    assert service["environment"]["GATEWAY_MODE"] == "demo"
    assert service["ports"][0]["host_ip"] == "127.0.0.1"
    assert not service.get("volumes")
