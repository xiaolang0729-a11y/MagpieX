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
    monkeypatch.setattr(start, "check_docker", lambda: "linux/amd64")
    monkeypatch.setattr(start, "check_port", lambda live, *, port=None, required=False: None)
    monkeypatch.setattr(start.sys, "platform", "linux")
    monkeypatch.setenv("MAGPIEX_AV_PAIR", "unrelated")
    monkeypatch.setenv("MAGPIEX_OWNER_TURNS", "1")
    monkeypatch.setenv("CODEX_CLOUD_THREAD_ID", "unrelated")
    invocations = []

    def docker(cmd, *, env, check):
        assert "CODEX_CLOUD_THREAD_ID" not in env and "MAGPIEX_AV_PAIR" not in env
        assert "MAGPIEX_OWNER_TURNS" not in env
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


@pytest.mark.parametrize("mode", ["demo", "connect"])
def test_service_health_checked_after_start_never_stop(session, monkeypatch, mode, capsys):
    probes = []

    def check_port(live, *, port=None, required=False):
        probes.append((live, required, len(session)))
        if required:
            raise start.SetupError("健康检查失败")

    monkeypatch.setattr(start, "check_port", check_port)
    monkeypatch.setattr(start.sys, "argv", ["start.py", mode])
    with pytest.raises(start.SetupError, match="健康检查失败"):
        start.main()
    assert "管理页" not in capsys.readouterr().out
    monkeypatch.setattr(start.sys, "argv", ["start.py", mode, "--stop"])
    start.main()
    assert probes == [(mode == "connect", False, 0), (mode == "connect", True, 1)]


@pytest.mark.parametrize("existing", [True, False])
def test_doctor_is_read_only_even_with_private_file(session, monkeypatch, capsys, existing):
    path = Path(".env")
    if existing:
        path.write_text("PRIVATE=never-show")
        path.chmod(0o600)
    # No config file reads or UUID prompts should be necessary.
    monkeypatch.setattr(Path, "read_text", lambda *a, **kw: pytest.fail("read file"))
    monkeypatch.setattr(start.getpass, "getpass", lambda *a: pytest.fail("interactive prompt"))
    monkeypatch.setattr(start.sys, "argv", ["start.py", "doctor"])
    start.main()
    output = capsys.readouterr().out
    assert "never-show" not in output and "python3 start.py connect" in output
    assert path.exists() == existing and not session


def test_doctor_handles_insecure_config_and_demo(session, monkeypatch):
    Path(".env").symlink_to("private")
    monkeypatch.setattr(start.sys, "argv", ["start.py", "doctor"])
    with pytest.raises(start.SetupError, match="0600"):
        start.main()
    monkeypatch.setattr(start, "check_docker", lambda: "linux/arm64")
    with pytest.raises(start.SetupError, match="amd64"):
        start.main()
    monkeypatch.setattr(start.sys, "argv", ["start.py", "doctor", "--demo"])
    start.main()
    monkeypatch.setattr(start.sys, "argv", ["start.py", "doctor", "--stop"])
    with pytest.raises(SystemExit):
        start.main()
    assert not session and Path(".env").is_symlink()


@pytest.mark.parametrize("version", ["2.19.8", "1.29.2", "unrecognized", "v2.2"])
def test_unsupported_compose_rejected_before_session(version, monkeypatch):
    answers = iter(["unix:///var/run/docker.sock", version])
    monkeypatch.setattr(start, "inspect_docker", lambda *args: next(answers))
    with pytest.raises(start.SetupError, match="Compose v2.20"):
        start.check_docker()


def test_local_docker_checks_are_bounded_and_do_not_inherit_session(monkeypatch):
    answers = iter([b"unix:///var/run/docker.sock", b"v2.20.0-desktop.1", b"linux/amd64"])
    monkeypatch.setenv("CODEX_THREAD_ID", "private")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "private")
    monkeypatch.setenv("ADMIN_KEY", "private")
    commands = []

    def run(command, *, env, check, capture_output, timeout):
        assert capture_output and check and timeout <= 15
        assert not {"CODEX_THREAD_ID", "COMPOSE_PROJECT_NAME", "ADMIN_KEY"} & env.keys()
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=next(answers))

    monkeypatch.setattr(start.subprocess, "run", run)
    assert start.check_docker() == "linux/amd64"
    assert commands[1][2:4] == ["--env-file", os.devnull]


def test_remote_docker_rejected_before_build(monkeypatch):
    answers = iter(["ssh://untrusted.example"])
    monkeypatch.setattr(start, "inspect_docker", lambda *args: next(answers))
    with pytest.raises(start.SetupError, match="请切换到本机") as exc:
        start.check_docker()
    assert "untrusted.example" not in str(exc.value)


def test_uuid_never_echoed_when_private_input_unavailable(session, monkeypatch):
    def unsafe(prompt):
        raise start.getpass.GetPassWarning()

    monkeypatch.setattr(start.getpass, "getpass", unsafe)
    with pytest.raises(start.SetupError, match="隐藏输入"):
        start.live_config()
    assert not session and not Path(".env").exists()


def test_config_cannot_override_compose_project(session):
    write_config(LOCAL, start.production_settings(THREAD))
    with Path(".env").open("a") as stream:
        stream.write("COMPOSE_PROJECT_NAME=another-service\n")
    with pytest.raises(start.SetupError, match="Docker"):
        start.live_config()
    assert not session


@pytest.mark.parametrize(
    ("status", "body", "success"),
    [
        (200, b'{"mode":"live","ok":true}', True),
        (200, b'{"mode":"demo","ok":true}', False),
        (200, b'{"mode":"live","ok":false}', False),
        (200, b'{"mode":"live","ok":1}', False),
        (200, b'{"mode":"live","ok":true}' + b" " * 512, False),
        (302, b"", False),
        (503, b'{"mode":"live","ok":true}', False),
        (200, b"not JSON", False),
    ],
)
def test_local_health_is_mode_specific_and_no_redirects(status, body, success, monkeypatch):
    events = []

    class Probe:
        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 3000) and timeout <= 3
            self.status = status

        def request(self, method, path):
            events.append((method, path))

        def getresponse(self):
            return self

        def read(self, limit):
            assert limit <= 1024
            return body

        def close(self):
            events.append("closed")

    monkeypatch.setattr(start.http.client, "HTTPConnection", Probe)
    if success:
        start.check_port(True, required=True)
    else:
        with pytest.raises(start.SetupError, match="3000"):
            start.check_port(True, required=True)
    assert events == [("GET", "/health"), "closed"]


def test_offline_port_normal_only_before_start(monkeypatch):
    def refuse(*args):
        raise ConnectionRefusedError()

    monkeypatch.setattr(start.http.client.HTTPConnection, "request", refuse)
    start.check_port(False)
    with pytest.raises(start.SetupError, match="3001"):
        start.check_port(False, required=True)


def test_connect_rejects_legacy_cli_mount_config(session):
    settings = start.production_settings(THREAD)
    settings["CODEX_HOST_BIN"] = "'/app/bin/legacy'"
    write_config(LOCAL, settings)
    with pytest.raises(start.SetupError, match="其他模式"):
        start.live_config()
    assert not session


@pytest.mark.parametrize("value", ["0", "1023", "65536", "03100", "3100:99", "+3100", "3e3"])
def test_block_invalid_host_ports_before_creation(session, monkeypatch, value):
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect", "--port", value])
    with pytest.raises(start.SetupError):
        start.main()
    assert not Path(".env").exists() and not session


def test_alternative_host_port_survives_restart(session, monkeypatch, capsys):
    checked = []
    monkeypatch.setattr(start, "check_port", lambda live, *, port, required=False: checked.append(port))
    monkeypatch.setenv("MAGPIEX_HOST_PORT", "4444")
    assert "MAGPIEX_HOST_PORT" not in start.docker_env()
    monkeypatch.setattr(start.sys, "argv", ["start.py", "doctor", "--port", "3100"])
    start.main()
    assert not Path(".env").exists() and not session
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect", "--port", "3100"])
    start.main()
    cfg = Path(".env").read_text()
    assert "MAGPIEX_HOST_PORT=3100\n" in cfg
    assert "PUBLIC_URL=http://127.0.0.1:3100\n" in cfg
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect"])
    start.main()
    assert checked == [3100] * 5
    assert capsys.readouterr().out.count("管理页 http://127.0.0.1:3100/") == 2
    monkeypatch.setattr(start.sys, "argv", ["start.py", "connect", "--port", "3101"])
    with pytest.raises(start.SetupError, match="不会更改"):
        start.main()
    assert len(session) == 2 and Path(".env").read_text() == cfg


@pytest.mark.parametrize("port", [3000, 3100])
def test_docker_mapping_stays_on_loopback(tmp_path, monkeypatch, port):
    import json
    import shutil

    root = Path(__file__).resolve().parents[1]
    if (
        not shutil.which("docker")
        or subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode
    ):
        pytest.skip("Docker Compose v2 required")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(start.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(start.getpass, "getpass", lambda prompt: THREAD)
    monkeypatch.setattr(start, "check_port", lambda *args, **kwargs: None)
    start.live_config(port if port != 3000 else None)
    shutil.copyfile(root / "compose.production.yaml", tmp_path / "compose.production.yaml")
    monkeypatch.setenv("MAGPIEX_HOST_PORT", "4100")
    cfg = subprocess.check_output(
        [
            "docker",
            "compose",
            "--env-file",
            ".env",
            "-f",
            "compose.production.yaml",
            "config",
            "--format",
            "json",
        ],
        env=start.docker_env(),
        timeout=10,
    )
    service = json.loads(cfg)["services"]["gateway"]
    [bound] = service["ports"]
    assert bound["host_ip"] == "127.0.0.1" and bound["target"] == 3000
    assert int(bound["published"]) == port
    assert service["environment"]["PUBLIC_URL"] == f"http://127.0.0.1:{port}"


@pytest.mark.parametrize("name", ["magpiex_", "magpiex_-demo", "微信助手"])
def test_doctor_rejects_invalid_compose_names_before_asking_for_credentials(
    session, tmp_path, monkeypatch, name
):
    folder = tmp_path / name
    folder.mkdir()
    monkeypatch.setattr(start, "ROOT", folder)
    monkeypatch.setattr(start.sys, "argv", ["start.py", "doctor"])
    with pytest.raises(start.SetupError, match="目录名"):
        start.main()
    assert not session
    assert not (folder / ".env").exists()
