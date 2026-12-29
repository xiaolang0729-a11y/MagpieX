"""All workspace installs use disposable directories and synthetic identities."""

import os
import runpy
import subprocess
import sys
from hashlib import sha256
from uuid import uuid4

import pytest

from gateway.av_transfer import paired
from tools import pair_av, receive, submit_image, submit_office, wechat_turn

ORIGIN = "https://gateway.example.test"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    thread = str(uuid4())
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setattr(pair_av, "HOME", tmp_path / "isolated")
    return sha256(thread.encode()).hexdigest()


def test_installer_pins_helpers_offline_and_reuses_identity(workspace, capsys, monkeypatch):
    pair_av.install(ORIGIN)
    prefix, config = capsys.readouterr().out.strip().split("=", 1)
    assert prefix == "MAGPIEX_AV_PAIR"
    gateway = paired(config, ORIGIN, workspace)
    assert gateway is not None
    assert str(pair_av.HOME) not in config and os.environ["CODEX_THREAD_ID"] not in config
    for file in pair_av.HOME.iterdir():
        assert not file.stat().st_mode & 0o077
    # No command-line URL or ambient endpoint variable can redirect a helper.
    monkeypatch.setenv("PUBLIC_URL", "https://other.example.test")
    for script, args, path in (
        ("receive.py", ["probe", workspace], "/av/pull"),
        ("submit_image.py", ["probe", b""], "/av/result"),
        ("submit_office.py", ["probe"], "/av/office"),
    ):
        module = runpy.run_path(str(pair_av.HOME / script))
        assert module["request"](*args).full_url == ORIGIN + path
    turn = runpy.run_path(str(pair_av.HOME / "wechat_turn.py"))
    assert turn["ORIGIN"] == ORIGIN
    assert turn["_pairing"]()[0] == workspace
    guide = pair_av.HOME / "turn_guide.py"
    assert guide.read_bytes() == (pair_av.ROOT / "gateway" / guide.name).read_bytes()
    guide.unlink()
    pair_av.install(ORIGIN)
    assert guide.read_bytes() == (pair_av.ROOT / "gateway" / guide.name).read_bytes()
    assert capsys.readouterr().out.strip() == f"{prefix}={config}"
    with pytest.raises(SystemExit):
        pair_av.install("https://other.example.test")
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid4()))
    with pytest.raises(SystemExit):
        pair_av.install(ORIGIN)


@pytest.mark.parametrize(
    "invalid",
    [
        "",
        "http://gateway.example.test",
        "https://localhost",
        "https://127.0.0.1",
        "https://user@gateway.example.test",
        ORIGIN + ":8080",
        ORIGIN + "/",
        ORIGIN + "?redirect",
        ORIGIN + "#frag",
        ORIGIN + "\n",
        ORIGIN + "'",
    ],
)
def test_only_canonical_bare_https_origin_is_allowed(workspace, invalid):
    with pytest.raises(SystemExit):
        pair_av.install(invalid)
    assert not pair_av.HOME.exists()
    assert paired(f"v1:{workspace}:{'ab' * 32}:{invalid}", invalid, workspace) is None


def test_rejects_unbound_or_mismatched_gateway_config(workspace, capsys):
    pair_av.install(ORIGIN)
    config = capsys.readouterr().out.strip().split("=", 1)[1]
    _, _, key, _ = config.split(":", 3)
    for invalid in (
        "",
        "v1",
        config + "\n",
        config.replace("v1:", "v2:"),
        config.replace(key, "missing"),
        config.replace(key, "00" * 32),
        config.replace(workspace, ""),
    ):
        assert paired(invalid, ORIGIN, workspace) is None
    assert paired(config, "https://other.example.test", workspace) is None
    assert paired(config, ORIGIN, "0" * 64) is None


def test_no_default_destination_for_uninstalled_helpers():
    with pytest.raises(ValueError, match="not installed"):
        wechat_turn.fetch(None)
    for helper, args in [
        (receive, ["probe", ""]),
        (submit_image, ["probe", b""]),
        (submit_office, ["probe"]),
    ]:
        with pytest.raises(ValueError, match="not installed"):
            helper.request(*args)


def test_isolated_paired_sender_has_its_own_file_rules(workspace, capsys, tmp_path):
    pair_av.install(ORIGIN)
    capsys.readouterr()
    helper = pair_av.HOME / "submit_office.py"
    rules = pair_av.HOME / "result_formats.py"
    assert rules.read_bytes() == (pair_av.ROOT / "gateway" / rules.name).read_bytes()
    # Build a request against a disposable workspace. Never open a connection.
    script = """
import runpy, sys
from pathlib import Path
sender = runpy.run_path(sys.argv[1])
base = Path.cwd()
batch = "ab" * 16
directory = base / ("bd-office-" + batch)
directory.mkdir(mode=0o700)
(directory / "sample.txt").write_bytes(b"generated file")
request = sender["request"]
request.__globals__["BASE"] = base
req = request(batch)
assert req.full_url == sys.argv[2] + "/av/office"
assert req.data == b"sample.txt\\ngenerated file"
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(helper), ORIGIN],
        cwd=tmp_path,
        check=True,
        timeout=15,
    )


def test_installer_rejects_unsafe_state(workspace):
    pair_av.HOME.mkdir(mode=0o700)
    pair_av.HOME.chmod(0o755)
    with pytest.raises(SystemExit):
        pair_av.install(ORIGIN)
    pair_av.HOME.chmod(0o700)
    (pair_av.HOME / "signing.key").symlink_to(pair_av.HOME.parent / "outside")
    with pytest.raises(SystemExit):
        pair_av.install(ORIGIN)
    assert not (pair_av.HOME.parent / "outside").exists()
