"""Administrator-initiated device login for the operator's own trusted CLI.

Only the initiating, authenticated local UI may receive the one-time prompt.
The caller must prevent caching, framing and cross-origin access.
"""

import asyncio
import fcntl
import os
import re
import signal
import time
from contextlib import asynccontextmanager, contextmanager, suppress

from .cloud_cli import CloudCLI

_URL = "https://auth.openai.com/codex/device"
_CHECK_SECONDS = 8
_PROMPT_SECONDS = 30
_DEVICE_SECONDS = 15 * 60
_OUTPUT_LIMIT = 16 * 1024
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class DeviceError(Exception):
    """No CLI output or diagnostic may cross the API boundary."""


@contextmanager
def _private_home(home, *, reserve):
    # A directory lock also excludes a second worker using the same CLI home.
    # No authentication files are read, copied or modified by this module.
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError
        if reserve:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


async def _lines(stream):
    total = 0
    while raw := await stream.readline():
        total += len(raw)
        if total > _OUTPUT_LIMIT:
            raise DeviceError
        line = _ANSI.sub("", raw.decode("utf-8")).strip(" \r\n\t")
        if line:
            yield line


async def _prompt(lines):
    # The official CLI prints a URL and code on dedicated lines with ANSI SGR.
    # Never derive the returned origin, lifetime or other fields from arbitrary text.
    async for line in lines:
        if line == _URL:
            break
        if "://" in line:
            raise DeviceError
    else:
        raise DeviceError
    if await anext(lines, "") != "2. Enter this one-time code (expires in 15 minutes)":
        raise DeviceError
    code = await anext(lines, "")
    if not re.fullmatch(r"[A-Z0-9]{4,5}-[A-Z0-9]{4,5}", code):
        raise DeviceError
    return code


class DeviceLogin:
    def __init__(self, runner: CloudCLI, store=None):
        self.state = "checking"
        self._runner = runner
        self._store = store
        self._rejected = bool(store and store.get("cloud_auth_rejected"))
        self._job = None
        self._closed = False

    def reject_login(self):
        # A local status check can still succeed after remote revocation.
        self._rejected = True
        self.state = "expired"
        if self._store:
            with self._store.db:
                self._store.put("cloud_auth_rejected", True)

    @asynccontextmanager
    async def _command(self, action):
        home = self._runner.home
        env = {
            "HOME": home,
            "CODEX_HOME": home,
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "NO_COLOR": "1",
        }
        if self._runner.inherit_network:
            names = {"http_proxy", "https_proxy", "no_proxy", "all_proxy", "ssl_cert_file", "ssl_cert_dir"}
            env.update((k, v) for k, v in os.environ.items() if k.lower() in names)
        proc = await asyncio.create_subprocess_exec(
            self._runner.binary,
            "login",
            action,
            cwd=home,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=_OUTPUT_LIMIT,
            start_new_session=True,
        )
        try:
            yield proc
        finally:
            if proc.returncode is None or not proc.stdout.at_eof():
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.communicate()

    async def _probe(self):
        async with asyncio.timeout(_CHECK_SECONDS), self._command("status") as proc:
            output = [line async for line in _lines(proc.stdout)]
            result = await proc.wait()
            if result == 0 and output and output[-1] == "Logged in using ChatGPT":
                return "signed_in"
            if result == 1 and output == ["Not logged in"]:
                return "signed_out"
            # Other providers, configuration errors and ambiguous responses
            # must never be interpreted as authorization to overwrite a login.
            return "unavailable"

    async def _authorize(self, ready):
        issued_at = time.time()
        expires = int(issued_at) + _DEVICE_SECONDS
        deadline = asyncio.get_running_loop().time() + expires - issued_at
        async with self._command("--device-auth") as proc:
            lines = _lines(proc.stdout)
            code = await _prompt(lines)
            if proc.returncode is not None or time.time() >= expires:
                raise DeviceError
            self.state = "pending"
            ready.set_result({"url": _URL, "code": code, "expires": expires})
            del ready, code
            async with asyncio.timeout_at(deadline):
                async for _ in lines:
                    pass
                result = await proc.wait()
        if result == 0 and await self._probe() == "signed_in":
            if self._store:
                with self._store.db:
                    self._store.put("cloud_auth_rejected", False)
            self._rejected = False
            self.state = "signed_in"
        else:
            self.state = "failed"

    async def _run(self, ready=None):
        previous = self.state
        # A periodic status check must not interrupt an authenticated media transfer.
        # Initial checks, actual failures and remote revocations still fail closed.
        if previous != "signed_in" or ready is not None:
            self.state = "checking"
        try:
            with _private_home(self._runner.home, reserve=ready is not None):
                self.state = await self._probe()
                if self._rejected and self.state in ("signed_in", "signed_out"):
                    if ready is None:
                        self.state = "expired"
                        return
                    self.state = "signed_out"
                if self.state != "signed_out":
                    return
                if ready is None:
                    if previous in {"failed", "expired"}:
                        self.state = previous
                    return
                self.state = "checking"
                login = self._authorize(ready)
                del ready  # Do not retain the one-use response while waiting for authorization.
                await login
        except TimeoutError:
            self.state = "expired" if self.state == "pending" else "failed"
        except OSError:
            self.state = "unavailable"
        except (DeviceError, ValueError):
            self.state = "failed"

    def _busy(self):
        return self._job is not None and not self._job.done()

    async def status(self) -> dict[str, str]:
        """Only probe the current login. Never initiate or redisplay a code."""
        if not self._closed and not self._busy():
            self._job = asyncio.create_task(self._run())
            await self._job
        return {"state": self.state}

    async def start(self) -> dict[str, str | int]:
        if self._closed or self._busy():
            raise DeviceError
        ready = asyncio.get_running_loop().create_future()
        job = self._job = asyncio.create_task(self._run(ready))
        try:
            async with asyncio.timeout(_CHECK_SECONDS + _PROMPT_SECONDS):
                await asyncio.wait((ready, job), return_when=asyncio.FIRST_COMPLETED)
        except (TimeoutError, asyncio.CancelledError) as exc:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)
            self.state = "failed"
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise DeviceError from None
        if not ready.done() or self._closed or self.state != "pending":
            raise DeviceError
        return ready.result()

    async def close(self) -> None:
        self._closed = True
        if self._busy():
            self._job.cancel()
            await asyncio.gather(self._job, return_exceptions=True)
        self.state = "unavailable"
