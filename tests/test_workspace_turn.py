"""Independent origin-pinned turn protocol checks with a disposable workspace key."""

import json
import secrets
from hashlib import sha256
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.requests import Request

from gateway import workspace_turn

ORIGIN = "https://gateway.example.org"
TARGET = sha256(b"test-thread").hexdigest()
TASK = "a" * 32
PROMPT = "  请核对资料\n"
VISIBLE = "【微信】" + PROMPT
DOC = {"number": 1, "format": "pdf", "image_numbers": [1], "content": "示例正文"}
NOW = 2_000_000_000


@pytest.fixture
def rig(monkeypatch):
    key = Ed25519PrivateKey.generate()
    clock = [10.0]
    monkeypatch.setattr(
        workspace_turn, "time", SimpleNamespace(time=lambda: NOW, monotonic=lambda: clock[0])
    )
    turns = workspace_turn.WorkspaceTurns(ORIGIN, SimpleNamespace(target=TARGET, public=key.public_key()))
    gateway = SimpleNamespace(
        generation=1,
        poll_state="online",
        device=SimpleNamespace(state="signed_in"),
        cloud=SimpleNamespace(owner_turns=True, target=TARGET),
    )

    def sign(
        action="open", token=None, *, text=VISIBLE, origin=ORIGIN, target=TARGET, stamp=NOW, signer=key
    ):
        token = token or secrets.token_hex(16)
        digest = "-" if text is None else sha256(text.encode()).hexdigest()
        base = f"MagpieX-Turn/1 POST {origin}/av/turn {target} {action} {stamp} {token} {digest}"
        return f"{action}.{stamp}.{token}.{digest}.{signer.sign(base.encode()).hex()}".encode()

    def call(auth, status, *, extra=(), **scope):
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/av/turn",
                "headers": [(b"content-length", b"0"), (b"x-magpiex-turn", auth), *extra],
                **scope,
            }
        )
        result = turns.exchange(request, gateway)
        assert result.status_code == status
        assert "no-store" in result.headers["cache-control"]
        if status == 200:
            assert result.media_type == "application/json"
            return json.loads(result.body)
        assert not result.body

    return turns, gateway, clock, sign, call


def start(turn):
    assert turn.prepare(PROMPT, [DOC], turn.task, None, False) == VISIBLE.encode()
    turn.started = True


def test_probe_lifecycle_and_preview_allowlist(rig):
    turns, _, _, sign, call = rig
    probe = sign("probe", text=None)
    call(probe, 204)
    call(probe, 403)
    call(sign(), 410)
    with turns.bind(1, TASK) as turn:
        call(sign(), 410)
        with pytest.raises(RuntimeError), turns.bind(1, TASK):
            pass
        with pytest.raises(ValueError):
            turn.prepare(PROMPT, [DOC], "b" * 32, None, False)
        source = dict(DOC, image_numbers=[1], sender="synthetic", uri="untrusted", raw=b"not a preview")
        assert turn.prepare(PROMPT, [source], TASK, None, False) == VISIBLE.encode()
        source["image_numbers"].append(2)
        source["content"] = "changed"
        with pytest.raises(ValueError):
            turn.prepare(PROMPT, [], TASK, None, False)
        call(sign(), 410)
        turn.started = True
        call(sign("probe", text=None), 204)
        call(sign(text=VISIBLE.strip()), 410)
        call(sign(text=PROMPT), 410)
        call(sign("read"), 410)
        opening = sign()
        reply = call(opening, 200)
        assert set(reply) == {"ticket"}
        ticket = reply["ticket"]
        call(opening, 403)
        call(sign(), 409)
        call(sign("read"), 410)
        call(sign("read", ticket, text=VISIBLE + "x"), 410)
        read = sign("read", ticket)
        assert call(read, 200) == {"task": TASK, "attachments": [DOC], "av": None, "voice": False}
        assert turn.claimed and not (turn.started or turn.ticket or turn.digest or turn.payload)
        call(read, 410)
        call(sign(), 410)
    assert turns.active is None
    call(read, 410)


def test_voice_is_bound_to_the_bare_source_and_not_the_hint(rig):
    turns, _, _, sign, call = rig
    voice = dict(DOC, format="wav", image_numbers=[], native_voice=True)
    with turns.bind(1, TASK) as turn:
        assert turn.prepare(PROMPT, [voice], TASK, "b" * 32, True) == "【微信】".encode()
        turn.started = True
        call(sign(), 410)
        ticket = call(sign(text="【微信】"), 200)["ticket"]
        result = call(sign("read", ticket, text="【微信】"), 200)
        assert result == {"task": TASK, "attachments": [voice], "av": "b" * 32, "voice": True}


def test_signature_binds_origin_target_action_and_time(rig):
    turns, _, _, sign, call = rig
    with turns.bind(1, TASK) as turn:
        start(turn)
        for auth in (
            b"",
            b"invalid",
            sign(signer=Ed25519PrivateKey.generate()),
            sign(target="f" * 64),
            sign(origin="https://other.example.org"),
            sign(stamp=NOW - 61),
            sign(stamp=NOW + 61),
            sign("probe"),
            sign(text=None),
            sign("read").replace(b"read.", b"open.", 1),
        ):
            call(auth, 403, extra=[(b"host", b"other.example.org")])
        assert not turn.ticket and not turn.claimed
        call(sign(), 200)


@pytest.mark.parametrize(
    "fields",
    [
        {"method": "GET"},
        {"path": "/av/pull"},
        {"query_string": b"x=y"},
        {"headers": []},
        *(
            {"extra": [(name, b"test")]}
            for name in (
                b"x-magpiex-turn",
                b"authorization",
                b"cookie",
                b"content-length",
                b"content-encoding",
                b"transfer-encoding",
                b"origin",
                b"x-bd-office",
                b"x-bd-image",
                b"x-bd-av",
            )
        ),
    ],
)
def test_request_must_be_unambiguous_and_header_only(rig, fields):
    _, _, _, sign, call = rig
    call(sign("probe", text=None), 403, **fields)


def test_expiry_revoke_and_same_message_on_the_next_turn(rig):
    turns, _, clock, sign, call = rig
    with turns.bind(1, TASK) as turn:
        start(turn)
        opening = sign()
        ticket = call(opening, 200)["ticket"]
        old = sign("read", ticket)
        clock[0] += 30
        call(old, 410)
        retry = call(sign(), 200)["ticket"]
        call(old, 410)
        previous = sign("read", retry)
    assert not turn.claimed and not turn.payload
    with turns.bind(1, "b" * 32) as turn:
        start(turn)
        call(opening, 403)
        ticket = call(sign(), 200)["ticket"]
        call(previous, 410)
        assert call(sign("read", ticket), 200)["task"] == "b" * 32
    with turns.bind(1, TASK) as turn:
        start(turn)
        clock[0] += 595
        ticket = call(sign(), 200)["ticket"]
        clock[0] += 5
        call(sign("read", ticket), 410)
        call(sign(), 410)
    with turns.bind(1, TASK) as turn:
        start(turn)
        ticket = call(sign(), 200)["ticket"]
        turns.revoke()
        assert turns.active is None and not turn.payload
        call(sign("read", ticket), 410)


@pytest.mark.parametrize(
    "changed",
    [
        {"generation": 2},
        {"poll_state": "expired"},
        {"poll_state": "offline"},
        {"device": None},
        {"device": SimpleNamespace(state="signed_out")},
        {"cloud": None},
        {"cloud": SimpleNamespace(target=TARGET, owner_turns=False)},
        {"cloud": SimpleNamespace(target="other", owner_turns=True)},
    ],
)
def test_recheck_binding_and_permission_before_returning_data(rig, changed):
    turns, gateway, _, sign, call = rig
    with turns.bind(1, TASK) as turn:
        start(turn)
        ticket = call(sign(), 200)["ticket"]
        vars(gateway).update(changed)
        call(sign("read", ticket), 410)
        assert not turn.claimed
