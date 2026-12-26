"""One expiring loopback test. No arbitrary messages, destinations or retries of writes."""

import argparse
import asyncio
import json
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

import httpx

from gateway.av_pair import valid_origin
from gateway.cloud_cli import CloudCLI, CloudError

_QUESTION = "只回复 7264"
_ANSWER = "7264"
_SECONDS = 12 * 60
_POLL = {"waiting", "online", "expired", "offline", "error"}
_STATES = {"waiting", "queued", "claimed", "sending", "replied", "unknown", "expired", "disabled"}


class InvalidPilot(Exception):
    pass


@contextmanager
def _private_directory(path):
    if not path.is_absolute():
        raise InvalidPilot
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise InvalidPilot
        yield directory
    finally:
        os.close(directory)


def _token(directory):
    fd = os.open("token", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or info.st_size not in (64, 65)
        ):
            raise InvalidPilot
        value = os.read(fd, 66)
        if not re.fullmatch(rb"[0-9a-fA-F]{64}\n?", value):
            raise InvalidPilot
        return value.decode("ascii").rstrip("\n")
    finally:
        os.close(fd)


def _mark(directory, stage, *, first=False):
    # Reserve the whole run before any network access. A crash or uncertain
    # outcome consumes the directory permanently, even if the file is empty.
    name = "state" if first else ".state.tmp"
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    with os.fdopen(fd, "w", encoding="ascii") as stream:
        stream.write(stage + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    if not first:
        os.replace(name, "state", src_dir_fd=directory, dst_dir_fd=directory)
    os.fsync(directory)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise InvalidPilot
    return data


async def _request(client, endpoint, body=None):
    method = "GET" if body is None else "POST"
    async with client.stream(method, endpoint, json=body, follow_redirects=False) as response:
        if (
            response.status_code != 200
            or response.headers.get("content-type", "").split(";")[0].lower() != "application/json"
            or response.headers.get("content-encoding", "identity") != "identity"
        ):
            raise InvalidPilot
        data = bytearray()
        async for block in response.aiter_bytes():
            if len(data) + len(block) > 4096:
                raise InvalidPilot
            data.extend(block)
    result = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(result, dict):
        raise InvalidPilot
    return result


async def _status(client, deadline=None):
    data = await _request(client, "status")
    if (
        set(data) != {"bound", "poll", "state", "expires"}
        or type(data["bound"]) is not bool
        or data["poll"] not in _POLL
        or data["state"] not in _STATES
        or type(data["expires"]) is not int
        or not 0 <= data["expires"] <= 253402300799
    ):
        raise InvalidPilot
    if deadline is not None:
        remaining = data["expires"] - time.time()
        if remaining <= 0 or data["state"] in {"expired", "disabled"} or data["poll"] == "expired":
            raise TimeoutError
        deadline.reschedule(min(deadline.when(), asyncio.get_running_loop().time() + remaining))
    return data


async def _worker(directory, client, runner, deadline):
    while True:
        status = await _status(client, deadline)
        if status["state"] == "queued" and status["bound"]:
            break
        if status["state"] != "waiting":
            return "unavailable"
        await asyncio.sleep(5)

    _mark(directory, "claiming")
    claim = await _request(client, "claim", {})
    if (
        set(claim) != {"id", "text"}
        or claim["text"] != _QUESTION
        or not isinstance(claim["id"], str)
        or not re.fullmatch(r"pilot_[A-Za-z0-9_-]{27}", claim["id"])
    ):
        return "rejected"

    delay = 5
    while True:
        status = await _status(client, deadline)
        if not status["bound"] or status["state"] != "claimed":
            return "unavailable"
        _mark(directory, "running")
        try:
            answer = await runner.run(_QUESTION)
        except CloudError as error:
            if error.code != "busy":
                return error.code
            # Only CloudCLI's proven pre-submission rejection permits another attempt.
            _mark(directory, "busy")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
        else:
            break

    if answer != _ANSWER:
        return "rejected"
    status = await _status(client, deadline)
    if not status["bound"] or status["state"] != "claimed":
        return "unavailable"
    _mark(directory, "sending")
    reply = await _request(client, "reply", {"id": claim["id"], "text": _ANSWER})
    return "replied" if set(reply) == {"accepted"} and reply["accepted"] is True else "unknown"


async def run(path, *, status_only=False, transport=None):
    origin = os.environ.get("MAGPIEX_PILOT_ORIGIN", "")
    if not valid_origin(origin):
        raise InvalidPilot
    with _private_directory(path) as directory:
        headers = {
            "Authorization": "Bearer " + _token(directory),
            "Accept-Encoding": "identity",
            "Cache-Control": "no-store",
        }
        async with httpx.AsyncClient(
            base_url=origin + "/api/pilot/",
            headers=headers,
            timeout=65,
            follow_redirects=False,
            transport=transport,
        ) as client:
            if status_only:
                async with asyncio.timeout(65):
                    return await _status(client)
            runner = CloudCLI(
                os.environ["CODEX_CLOUD_BIN"],
                os.environ["CODEX_CLOUD_HOME"],
                os.environ["CODEX_THREAD_ID"],
                timeout=165,
                inherit_network=True,
            )
            try:
                _mark(directory, "waiting", first=True)
            except FileExistsError:
                return "already_started"
            result = "unknown"
            try:
                async with asyncio.timeout(_SECONDS) as deadline:
                    result = await _worker(directory, client, runner, deadline)
            except (InvalidPilot, httpx.HTTPError, OSError, RecursionError, ValueError, TypeError):
                # No diagnostic, remote payload or credential may reach logs or the state file.
                result = "unknown"
            finally:
                _mark(directory, result)
            return result


def main():
    parser = argparse.ArgumentParser(description="一次性云端微信回环验收")
    parser.add_argument("directory", type=Path, help="含 token 文件的私有目录绝对路径")
    parser.add_argument("--status", action="store_true", help="仅读取验收状态")
    args = parser.parse_args()
    try:
        result = asyncio.run(run(args.directory, status_only=args.status))
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - never print a traceback containing a token
        result = "unknown"
    if isinstance(result, dict):
        print(json.dumps(result, separators=(",", ":")))
        return 0
    print(result)
    return 0 if result == "replied" else 1


if __name__ == "__main__":
    raise SystemExit(main())
