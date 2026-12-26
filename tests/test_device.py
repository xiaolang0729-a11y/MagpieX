"""Offline tests for explicit device authorization. Only a synthetic executable runs."""

import asyncio
import os
import sys
import time

import pytest

from gateway import device
from gateway.cloud_cli import CloudCLI
from gateway.device import DeviceError, DeviceLogin

THREAD = "a0000000-0000-8000-8000-000000000001"
URL = "https://auth.openai.com/codex/device"
CODE = "ABCD-EFGH"
PROMPT = (
    "\nWelcome to Codex [v\x1b[90m0.180.0\x1b[0m]\n"
    "\nFollow these steps to sign in with ChatGPT using device code authorization:\n"
    "\n1. Open this link in your browser and sign in to your account\n"
    f"   \x1b[94m{URL}\x1b[0m\n"
    "\n2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n"
    f"   \x1b[94m{CODE}\x1b[0m\n"
    "\n\x1b[90mContinue only if you started this login in Codex.\x1b[0m\n"
)


@pytest.fixture
def factory(tmp_path, monkeypatch):
    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    executable = tmp_path / "fake cli"
    for var in ("ADMIN_KEY", "OPENAI_API_KEY", "HTTPS_PROXY", "CODEX_HOME", "CODEX_API_KEY"):
        monkeypatch.setenv(var, "PRIVATE")

    def build(*, prompt=PROMPT, status="Not logged in", rc=1, finish=0, silent=False):
        executable.write_text(f"""#!{sys.executable}
import os
import sys
import time
from pathlib import Path

assert not any("PRIVATE" in item for item in os.environ.values())
assert Path(os.environ["HOME"]) == Path(os.environ["CODEX_HOME"]) == Path.cwd()
assert sys.stdin.read() == ""
with Path("calls").open("a") as fp:
    print(" ".join(sys.argv[1:]), file=fp)
if sys.argv[1:] == ["login", "status"]:
    if Path("authorized").exists():
        print("Logged in using ChatGPT", file=sys.stderr)
        sys.exit(0)
    print({status!r}, file=sys.stderr)
    sys.exit({rc})
assert sys.argv[1:] == ["login", "--device-auth"]
Path("pid").write_text(str(os.getpid()))
if not {silent!r}:
    print({prompt!r}, flush=True)
while not Path("finish").exists():
    time.sleep(0.01)
if {finish} == 0:
    Path("authorized").touch()
print("PRIVATE DETAIL", file=sys.stderr)
sys.exit({finish})
""")
        executable.chmod(0o700)
        return DeviceLogin(CloudCLI(str(executable), str(home), THREAD))

    return build, home


async def wait_for(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


def assert_reaped(home):
    with pytest.raises(ProcessLookupError):
        os.kill(int((home / "pid").read_text()), 0)


def test_status_never_starts_a_login_and_only_initiator_receives_prompt(factory, capsys):
    build, home = factory
    login = build()

    async def scenario():
        assert login.state == "checking"
        assert await login.status() == {"state": "signed_out"}
        assert (home / "calls").read_text().splitlines() == ["login status"]
        try:
            before = int(time.time())
            prompt = await login.start()
            assert set(prompt) == {"url", "code", "expires"}
            assert prompt["url"] == URL and prompt["code"] == CODE
            assert before + 900 <= prompt["expires"] <= int(time.time()) + 900
            assert await login.status() == {"state": "pending"}
            with pytest.raises(DeviceError) as exc:
                await login.start()
            assert str(exc.value) == ""
            (home / "finish").touch()
            await wait_for(lambda: login.state == "signed_in")
            assert await login.status() == {"state": "signed_in"}
            with pytest.raises(DeviceError):
                await login.start()
            assert (home / "calls").read_text().count("login --device-auth") == 1
        finally:
            await login.close()

    asyncio.run(scenario())
    assert_reaped(home)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "output,rc,state",
    [
        ("Logged in using ChatGPT", 0, "signed_in"),
        ("API key configured - PRIVATE", 0, "unavailable"),
        ("Logged in using access token", 0, "unavailable"),
        ("Failed to read PRIVATE", 1, "unavailable"),
        ("Not logged in", 0, "unavailable"),
        ("PRIVATE\nNot logged in", 1, "unavailable"),
    ],
)
def test_never_replace_a_login_or_guess_after_status_errors(factory, output, rc, state):
    build, home = factory
    login = build(status=output, rc=rc)

    async def scenario():
        assert await login.status() == {"state": state}
        with pytest.raises(DeviceError) as exc:
            await login.start()
        assert str(exc.value) == ""
        assert login.state == state
        assert not (home / "pid").exists()
        await login.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "prompt",
    [
        PROMPT.replace(URL, URL + "?secret=PRIVATE"),
        PROMPT.replace("auth.openai.com", "auth.openai.com.example.org"),
        PROMPT.replace("https", "http"),
        PROMPT.replace("auth.openai.com", "auth.openai.com@bad.example"),
        PROMPT.replace(URL, URL + "/"),
        "https://example.org\n" + PROMPT,
        PROMPT.replace("15 minutes", "60 minutes"),
        PROMPT.replace(CODE, "ABCD-EFGH PRIVATE"),
        PROMPT.replace(CODE, "PRIVATE"),
        PROMPT.replace(CODE, "ABCD-EFGH\x1b[2J"),
        "x" * 20000,
    ],
)
def test_reject_untrusted_prompt_and_output_overflow(factory, prompt, capsys):
    build, home = factory
    login = build(prompt=prompt)

    async def scenario():
        with pytest.raises(DeviceError) as exc:
            await login.start()
        assert str(exc.value) == ""
        assert login.state == "failed"
        await login.close()

    asyncio.run(scenario())
    assert_reaped(home)
    assert capsys.readouterr() == ("", "")


def test_exclusive_login_across_instances_and_shutdown(factory):
    build, home = factory
    login, other = build(), build()

    async def scenario():
        try:
            await login.start()
            with pytest.raises(DeviceError):
                await other.start()
            assert (home / "calls").read_text().count("login --device-auth") == 1
        finally:
            await other.close()
            await login.close()
        assert await login.status() == {"state": "unavailable"}
        with pytest.raises(DeviceError):
            await login.start()

    asyncio.run(scenario())
    assert_reaped(home)


def test_cancelled_request_before_prompt_kills_child(factory):
    build, home = factory
    login = build(silent=True)

    async def scenario():
        starting = asyncio.create_task(login.start())
        await wait_for(lambda: (home / "pid").exists())
        assert await login.status() == {"state": "checking"}
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        await login.close()

    asyncio.run(scenario())
    assert_reaped(home)


def test_silent_prompt_timeout_reaps_process_without_retry(factory, monkeypatch):
    build, home = factory
    login = build(silent=True)
    monkeypatch.setattr(device, "_CHECK_SECONDS", 0.4)
    monkeypatch.setattr(device, "_PROMPT_SECONDS", 0.3)

    async def scenario():
        with pytest.raises(DeviceError):
            await login.start()
        assert login.state == "failed"
        assert (home / "calls").read_text().count("login --device-auth") == 1
        await login.close()

    asyncio.run(scenario())
    assert_reaped(home)


def test_missing_binary_is_unavailable_and_never_discloses_path(factory):
    build, home = factory
    login = build()
    (home.parent / "fake cli").unlink()

    async def scenario():
        assert await login.status() == {"state": "unavailable"}
        with pytest.raises(DeviceError) as exc:
            await login.start()
        assert str(exc.value) == ""
        await login.close()

    asyncio.run(scenario())
    assert not (home / "calls").exists()


def test_expiry_terminates_login_and_never_restarts_it(factory, monkeypatch):
    build, home = factory
    login = build()
    monkeypatch.setattr(device, "_DEVICE_SECONDS", 2)

    async def scenario():
        await login.start()
        await wait_for(lambda: login.state == "expired")
        assert await login.status() == {"state": "expired"}
        assert (home / "calls").read_text().count("login --device-auth") == 1
        await login.close()

    asyncio.run(scenario())
    assert_reaped(home)


def test_failed_or_aborted_authorization_is_not_signed_in(factory):
    build, home = factory
    login = build(finish=1)

    async def scenario():
        await login.start()
        (home / "finish").touch()
        await wait_for(lambda: login.state == "failed")
        assert await login.status() == {"state": "failed"}
        await login.close()

    asyncio.run(scenario())
    assert_reaped(home)


def test_unsafe_cli_home_never_spawns_command(factory):
    build, home = factory
    login = build()
    home.chmod(0o755)

    async def scenario():
        assert await login.status() == {"state": "unavailable"}
        with pytest.raises(DeviceError):
            await login.start()
        await login.close()

    asyncio.run(scenario())
    assert not (home / "calls").exists()
