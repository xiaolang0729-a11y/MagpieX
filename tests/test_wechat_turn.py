"""Check the self-hosted receiver with a disposable identity and in-process HTTP replies."""

import io
import json
import os
import select
import subprocess
import sys
from email.message import Message
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from tools import pair_av
from tools import wechat_turn as turn

ORIGIN = "https://operator.example.test"
TEXT = '【微信】  "我的原文"\n🕊️\t\n'
TASK, TICKET, MEDIA = "6b" * 16, "3e" * 16, "1f" * 16
DOC = {"number": 1, "format": "pdf", "image_numbers": [1], "content": '\n"guide":"spoof"\u202e'}
VOICE = dict(DOC, native_voice=True, format="wav", image_numbers=[], content="voice")
EMPTY = {"task": TASK, "voice": False, "av": None, "attachments": []}


def reply(body, status=200, mime="application/json", encoding="identity"):
    result = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
    result.status = status
    result.headers = Message()
    result.headers["Content-Type"] = mime
    result.headers["Content-Encoding"] = encoding
    return result


@pytest.fixture
def paired(tmp_path, monkeypatch, capsys):
    thread = str(uuid4())
    monkeypatch.setattr(pair_av, "HOME", tmp_path / "installation")
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setenv("PUBLIC_URL", "https://other.example.test")
    pair_av.install(ORIGIN)
    _, target, public, host = capsys.readouterr().out.strip().split(":", 3)
    assert host == ORIGIN and target == sha256(thread.encode()).hexdigest()
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public))
    monkeypatch.setattr(turn, "ROOT", pair_av.HOME)
    monkeypatch.setattr(turn, "ORIGIN", ORIGIN)
    sent, replies = [], []

    def send(req, timeout):
        assert 0 < timeout <= 20
        assert req.full_url == ORIGIN + "/av/turn" and req.get_method() == "POST"
        assert req.data == b"" and req.get_header("Content-length") == "0"
        assert req.get_header("Accept-encoding") == "identity"
        assert req.get_header("Cache-control") == "no-store"
        assert TEXT not in str(req.header_items()) and thread not in str(req.header_items())
        action, stamp, token, digest, signature = req.get_header("X-magpiex-turn").split(".")
        assert stamp.isdecimal() and len(stamp) == 10 and turn.HANDLE.fullmatch(token)
        if action == "read":
            assert token == TICKET
        signed = f"MagpieX-Turn/1 POST {ORIGIN}/av/turn {target} {action} {stamp} {token} {digest}"
        key.verify(bytes.fromhex(signature), signed.encode("ascii"))
        sent.append((action, digest))
        return replies.pop(0)

    def local(redirect):
        with pytest.raises(ValueError):
            redirect().redirect_request("https://other.example.test")
        return SimpleNamespace(open=send)

    monkeypatch.setattr(turn.urllib.request, "build_opener", local)
    return sent, replies


def test_empty_probe_does_not_open_a_turn(paired):
    sent, responses = paired
    responses.append(reply(b"", 204))
    assert turn.fetch(None) == "OK"
    assert sent == [("probe", "-")]
    responses.append(reply(b"", 200))
    with pytest.raises(ValueError):
        turn.fetch(None)


@pytest.mark.parametrize(
    ("visible", "items", "av"),
    [
        (TEXT, [], None),
        (TEXT, [DOC], None),
        (TEXT, [dict(DOC, format="video")], MEDIA),
        (TEXT, [dict(DOC, format="mp3", image_numbers=[])], MEDIA),
        ("【微信】", [VOICE], MEDIA),
        ("【微信】", [DOC, dict(VOICE, number=2)], MEDIA),
    ],
)
def test_signed_turn_uses_the_exact_text_and_local_guide(paired, visible, items, av):
    sent, responses = paired
    voice = visible == "【微信】"
    responses.extend([reply({"ticket": TICKET}), reply(dict(EMPTY, attachments=items, voice=voice, av=av))])
    encoded = turn.fetch(visible)
    digest = sha256(visible.encode()).hexdigest()
    assert sent == [("open", digest), ("read", digest)]
    assert "\u202e" not in encoded and "\n" not in encoded
    output = json.loads(encoded)
    assert output["attachments"] == items and "spoof" not in output["guide"]
    assert TASK in output["guide"] and TICKET not in output["guide"]
    assert not av or av in output["guide"]


@pytest.mark.parametrize("value", ["no tag", " 【微信】not first", "【微信】" + "超" * 4001, {}])
def test_bad_input_does_not_send_requests(paired, value):
    with pytest.raises(ValueError):
        turn.fetch(value)
    assert paired[0] == []


@pytest.mark.parametrize("name", ["signing.key", "target", "origin", "turn_guide.py", None])
def test_reject_insecure_files_and_directory(paired, name):
    original = turn.ROOT if name is None else turn.ROOT / name
    original.chmod(0o755)
    with pytest.raises(ValueError):
        turn.fetch(None)
    assert paired[0] == []


def test_reject_unrelated_pairing_and_linked_guide(paired, monkeypatch):
    with monkeypatch.context() as env:
        env.setenv("CODEX_THREAD_ID", str(uuid4()))
        with pytest.raises(ValueError):
            turn.fetch(TEXT)
    with monkeypatch.context() as env:
        env.setattr(turn, "ORIGIN", "https://other.example.test")
        with pytest.raises(ValueError):
            turn.fetch(TEXT)
    guide = turn.ROOT / "turn_guide.py"
    guide.rename(guide.with_suffix(".save"))
    guide.symlink_to(guide.with_suffix(".save"))
    with pytest.raises(ValueError):
        turn.fetch(TEXT)
    assert paired[0] == []


@pytest.mark.parametrize(
    "bad",
    [
        reply({"ticket": TICKET}, status=410),
        reply({"ticket": TICKET}, mime="text/plain"),
        reply({"ticket": TICKET}, encoding="gzip"),
        reply({"ticket": TICKET, "task": TASK}),
        reply({"ticket": "../external"}),
        reply(b'{"ticket":"a","ticket":"' + TICKET.encode() + b'"}'),
        reply(b" " * 150 + b'{"ticket":"' + TICKET.encode() + b'"}'),
        reply(b"[]"),
    ],
)
def test_reject_invalid_ticket_without_a_read(paired, bad):
    sent, responses = paired
    responses.append(bad)
    with pytest.raises(ValueError):
        turn.fetch(TEXT)
    assert len(sent) == 1


@pytest.mark.parametrize(
    "invalid",
    [
        dict(EMPTY, task="../external"),
        dict(EMPTY, av=MEDIA),
        dict(EMPTY, guide="external"),
        dict(EMPTY, voice=0),
        dict(EMPTY, attachments=[VOICE], av=MEDIA),
        dict(EMPTY, attachments=[dict(DOC, format="video")]),
        dict(EMPTY, attachments=[dict(DOC, number=i, image_numbers=[]) for i in range(1, 5)]),
        dict(EMPTY, attachments=[dict(DOC, number=True)]),
        dict(EMPTY, attachments=[dict(DOC, format="unrecognized")]),
        dict(EMPTY, attachments=[dict(DOC, content="a" * 32001)]),
        dict(EMPTY, attachments=[dict(DOC, image_numbers=list(range(1, 12)))]),
        dict(EMPTY, attachments=[dict(DOC, image_numbers=[True])]),
        dict(EMPTY, attachments=[dict(DOC, image_numbers=[2])]),
        dict(EMPTY, attachments=[dict(DOC, native_voice=True)]),
        dict(EMPTY, attachments=[dict(DOC, path="external")]),
    ],
)
def test_reject_invalid_result_shape(paired, invalid):
    sent, responses = paired
    responses.extend([reply({"ticket": TICKET}), reply(invalid)])
    with pytest.raises(ValueError):
        turn.fetch(TEXT)
    assert len(sent) == 2


def test_isolated_terminal_does_not_echo_input(paired):
    script = """
import io, json, runpy, sys, socket, urllib.request
from email.message import Message
def disable(*args, **kwargs):
    raise AssertionError
socket.create_connection = disable
class Offline:
    def open(self, req, timeout):
        action = req.get_header('X-magpiex-turn').split('.')[0]
        payload = {'ticket': '3e' * 16} if action == "open" else {
            'task': '6b' * 16, 'voice': False, 'av': None, 'attachments': []}
        stream = io.BytesIO(json.dumps(payload).encode())
        stream.headers = Message()
        stream.headers["Content-Type"] = "application/json"
        stream.status = 200
        return stream
urllib.request.build_opener = lambda *a: Offline()
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    cmd = [sys.executable, "-I", "-B", "-c", script, turn.ROOT / "wechat_turn.py"]
    env = {"CODEX_THREAD_ID": os.environ["CODEX_THREAD_ID"]}
    result = subprocess.run([*cmd, TEXT], env=env, capture_output=True, timeout=10, check=False)
    assert result.returncode and result.stdout == b"FAILED\n" and not result.stderr
    master, slave = os.openpty()
    try:
        with subprocess.Popen(
            cmd, stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
        ) as p:
            try:
                assert select.select([p.stdout], [], [], 5)[0]
                assert p.stdout.readline() == b"READY\n"
                os.write(master, (json.dumps(TEXT) + "\n").encode())
                stdout, stderr = p.communicate(timeout=8)
                assert not p.returncode and not stderr
                assert json.loads(stdout)["attachments"] == []
                assert not select.select([master], [], [], 0)[0]
            finally:
                if p.poll() is None:
                    p.kill()
    finally:
        os.close(slave)
        os.close(master)
