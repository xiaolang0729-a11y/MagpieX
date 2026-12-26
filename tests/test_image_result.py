"""Offline reverse channel tests. All identities, keys, images and HTTP requests are disposable."""

import asyncio
import base64
import io
import os
import select
import subprocess
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin

from gateway import image_result
from tools import pair_av
from tools import submit_image as sender

ORIGIN = "https://gateway.example.test"


@pytest.fixture
def pair(tmp_path, monkeypatch):
    thread = str(uuid4())
    root = tmp_path / "isolated"
    root.mkdir(mode=0o700)
    target = sha256(thread.encode()).hexdigest()
    key = Ed25519PrivateKey.generate()
    for name, payload in [("target", target.encode()), ("signing.key", key.private_bytes_raw())]:
        path = root / name
        path.write_bytes(payload)
        path.chmod(0o600)
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setattr(sender, "ROOT", root)
    monkeypatch.setattr(sender, "ORIGIN", ORIGIN)
    slot = image_result.ImageResult(target, key.public_key().public_bytes_raw())
    gw = SimpleNamespace(
        generation=42,
        poll_state="online",
        device=SimpleNamespace(state="signed_in"),
        cloud=SimpleNamespace(target=target),
    )
    return slot, gw


def signed(batch, raw):
    req = sender.request(batch, raw)
    assert req.full_url == sender.ORIGIN + "/av/result" and req.get_method() == "POST" and req.data == raw
    return {k.lower(): v for k, v in req.header_items()}


def image():
    buf = io.BytesIO()
    meta = PngImagePlugin.PngInfo()
    meta.add_text("Comment", "private-metadata")
    Image.new("RGB", (20, 40), "green").save(buf, "PNG", pnginfo=meta)
    return buf.getvalue()


def test_real_decoder_single_jpeg_and_only_within_turn(pair):
    slot, gw = pair
    app = FastAPI()

    @app.post("/av/result")
    async def result(request: Request):
        return await slot.receive(request, gw)

    raw = image()
    with TestClient(app) as client:

        def post(headers):
            return client.post("/av/result", content=raw, headers=headers)

        assert client.post("/av/result", headers=signed("probe", b"")).status_code == 204
        with slot.open(gw.generation) as batch:
            assert slot.jpeg is None
            with pytest.raises(RuntimeError), slot.open(gw.generation):
                pass
            headers = signed(batch, raw)
            assert post({}).status_code == 403
            assert post(signed("0" * 32, raw)).status_code == 410
            response = post(headers)
            assert response.status_code == 204 and not response.content
            assert "no-store" in response.headers["cache-control"]
            assert b"private-metadata" not in slot.jpeg
            with Image.open(io.BytesIO(slot.jpeg)) as picture:
                assert picture.format == "JPEG" and picture.size == (20, 40)
            assert post(headers).status_code == 410
            assert post(signed(batch, raw)).status_code == 410
        assert slot.jpeg is slot.current is None
        with slot.open(gw.generation):
            assert post(headers).status_code == 410
            assert slot.jpeg is None


def request(headers, body=b"", *, receive=None, path="/av/result", query=b""):
    if receive is None:

        async def receive():
            return {"type": "http.request", "body": body}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "query_string": query,
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        },
        receive,
    )


def test_reject_before_reading_and_signature_cannot_cross_sessions_or_operations(pair, monkeypatch):
    slot, gw = pair
    reader = AsyncMock(side_effect=AssertionError("read before authenticating"))
    with slot.open(gw.generation) as batch:
        valid = signed(batch, b"foo")
        wrong_pair = image_result.ImageResult(
            slot.target, Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        )
        req = request(valid, receive=reader)
        assert asyncio.run(wrong_pair.receive(req, gw)).status_code == 403
        with monkeypatch.context() as patch:
            patch.setattr(slot, "target", "0" * 64)
            assert asyncio.run(slot.receive(req, gw)).status_code == 403
        with monkeypatch.context() as patch:
            patch.setattr(sender.time, "time", lambda: 1700000000)
            stale = signed(batch, b"foo")
        for invalid in (
            {},
            stale,
            {"x-bd-av": valid["x-bd-image"]},
            dict(valid, origin="https://example.invalid"),
            dict(valid, authorization="Bearer test"),
            dict(valid, cookie="foo"),
            {**valid, "content-encoding": "gzip"},
            {**valid, "transfer-encoding": "chunked"},
            {**valid, "content-length": "1"},
            {**valid, "content-length": str(sender.LIMIT + 1)},
            {**valid, "x-bd-image": valid["x-bd-image"][:-2] + "ff00"},
        ):
            assert asyncio.run(slot.receive(request(invalid, receive=reader), gw)).status_code == 403
        for change in ({"path": "/av/pull"}, {"query": b"k=v"}):
            assert (
                asyncio.run(slot.receive(request(valid, receive=reader, **change), gw)).status_code == 403
            )
        assert not slot.current.claimed
        reader.assert_not_awaited()


@pytest.mark.parametrize(
    "failure", ["changed_body", "short", "long", "disconnect", "timeout", "invalid_image"]
)
def test_bounded_body_and_failed_request_cannot_be_replayed(pair, monkeypatch, failure):
    slot, gw = pair
    raw = b"bad"

    async def receive():
        if failure == "timeout":
            await asyncio.Event().wait()
        if failure == "disconnect":
            return {"type": "http.disconnect"}
        body = {"changed_body": b"BAD", "short": b"ba", "long": b"bad!"}.get(failure, raw)
        return {"type": "http.request", "body": body}

    if failure == "timeout":
        monkeypatch.setattr(image_result, "RECEIVE_TIMEOUT", 0.01)
    with slot.open(gw.generation) as batch:
        headers = signed(batch, raw)
        response = asyncio.run(slot.receive(request(headers, receive=receive), gw))
        assert response.status_code == {"timeout": 408, "invalid_image": 422}.get(failure, 400)
        assert not response.body and slot.jpeg is None
        assert asyncio.run(slot.receive(request(headers, raw), gw)).status_code == 410


@pytest.mark.parametrize("event", ["expired", "rebind", "revoke", "signout", "stale", "target"])
def test_concurrent_and_late_decode_cannot_replace_result(pair, monkeypatch, event):
    slot, gw = pair

    async def check():
        started, finish = asyncio.Event(), asyncio.Event()

        async def extract(raw, kind):
            assert raw == b"foo" and kind == "image"
            started.set()
            await finish.wait()
            return "", [b"stale"]

        monkeypatch.setattr(image_result.media_pipeline, "extract", extract)
        with slot.open(gw.generation) as batch:
            headers = signed(batch, b"foo")
            first = asyncio.create_task(slot.receive(request(headers, b"foo"), gw))
            await asyncio.wait_for(started.wait(), 1)
            assert (await slot.receive(request(headers, b"foo"), gw)).status_code == 410
            if event == "expired":
                gw.poll_state = "expired"
            if event == "rebind":
                gw.generation += 1
            if event == "revoke":
                slot.current = None
            if event == "signout":
                gw.device.state = "signed_out"
            if event == "stale":
                slot.current.deadline = 0
            if event == "target":
                gw.cloud.target = "different"
            finish.set()
            assert (await first).status_code == 410
            assert slot.jpeg is None

    asyncio.run(check())


def test_sender_rejects_wrong_thread_insecure_key_or_file_input(pair, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setenv("CODEX_THREAD_ID", str(uuid4()))
        with pytest.raises(ValueError):
            sender.request("probe", b"")
    for name in ["target", "signing.key"]:
        path = sender.ROOT / name
        path.chmod(0o644)
        with pytest.raises(ValueError):
            sender.request("probe", b"")
        path.chmod(0o600)
    for batch in ["../file", "https://example.invalid/", "X" * 32, "0" * 33, "0" * 32 + "\n", "probe"]:
        with pytest.raises(ValueError):
            sender.request(batch, image())
    for payload in (b"0\n", b"4\na", b"4\n!!!!", b"8\nZmlsZQ==", b"100000000\n", b"../../file"):
        with pytest.raises(ValueError):
            sender.read_image(io.BytesIO(payload))
    with pytest.raises(ValueError):
        sender.NoRedirect().redirect_request("https://example.invalid")


def test_isolated_sender_private_tty_multichunk_and_signed_empty_probe(tmp_path, monkeypatch):
    # Run the real entry point, but intercept urllib before any network access.
    program = """
import runpy, sys, socket, urllib.request, hashlib, os
def disabled(*args, **kwargs):
    raise AssertionError()
socket.create_connection = disabled
class Mock:
    status = 204
    def open(self, req, *, timeout):
        assert req.full_url == "https://gateway.example.test/av/result"
        assert hashlib.sha256(req.data).hexdigest() == os.environ["CHECKSUM"]
        assert req.has_header("X-bd-image")
        return self
    def __enter__(self): return self
    def __exit__(self,*args): pass
urllib.request.build_opener = lambda *args: Mock()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    monkeypatch.setenv("CODEX_THREAD_ID", str(uuid4()))
    monkeypatch.setattr(pair_av, "HOME", tmp_path / "receiver")
    pair_av.install(ORIGIN)
    script = pair_av.HOME / "submit_image.py"
    cmd = ["/usr/bin/python3", "-I", "-B", "-c", program, script]
    env = {"CODEX_THREAD_ID": os.environ["CODEX_THREAD_ID"], "CHECKSUM": sha256(b"").hexdigest()}
    probe = subprocess.run([*cmd, "probe"], capture_output=True, env=env, timeout=8, check=True)
    assert probe.stdout == b"OK\n" and not probe.stderr
    raw = image() + b"private-data" * 12000
    env["CHECKSUM"] = sha256(raw).hexdigest()
    encoded = base64.b64encode(raw)
    master, slave = os.openpty()
    try:
        with subprocess.Popen([*cmd, "1" * 32], stdin=slave, stdout=slave, stderr=slave, env=env) as proc:
            try:
                assert select.select([master], [], [], 5)[0]
                assert os.read(master, 256) == b"READY\n"
                remaining = memoryview(str(len(encoded)).encode() + b"\n" + encoded)
                while remaining:
                    assert select.select([], [master], [], 5)[1]
                    remaining = remaining[os.write(master, remaining[:3072]) :]
                assert proc.wait(timeout=5) == 0
                assert os.read(master, 256) == b"OK\n"
                assert not select.select([master], [], [], 0)[0]
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        os.close(master)
        os.close(slave)
