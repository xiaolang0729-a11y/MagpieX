"""A one-shot challenge against disposable local SQLite state. No external clients."""

from concurrent.futures import ThreadPoolExecutor

import pytest
from cryptography.fernet import Fernet

from gateway import store as storage
from gateway.pilot import Pilot
from gateway.store import StateError, Store, digest

ACCOUNT = {"user_id": "alice@im.wechat", "bot_id": "sample@im.bot", "token": "private-token"}
TEXT = "只回复 7264"
MSG = {"id": "5", "sender": ACCOUNT["user_id"], "text": "/codex " + TEXT, "context": "private-context"}
SOURCE = digest(ACCOUNT["user_id"] + ":5")
TOKEN = "disposable-local-test-token"
HASH = digest(TOKEN)


@pytest.fixture
def store():
    db = Store(":memory:", Fernet.generate_key())
    db.bind(ACCOUNT)
    yield db
    db.db.close()


@pytest.fixture
def pilot(store):
    return Pilot(store, HASH, storage.now() + 300)


def receive(pilot, *, msg=MSG, account=ACCOUNT, text=TEXT, source=SOURCE):
    with pilot.store.db:
        return pilot.enqueue(account, msg, text, source)


def test_configuration_and_authorization(store):
    expires = storage.now() + 300
    for invalid in ("", HASH.upper(), HASH[:-1], HASH + "0", "g" * 64, None):
        with pytest.raises(ValueError):
            Pilot(store, invalid, expires)
    for invalid in (True, -1, 0, str(expires), float(expires), expires * 1000):
        with pytest.raises(ValueError):
            Pilot(store, HASH, invalid)
    pilot = Pilot(store, HASH, expires)
    assert pilot.agent == "codex"
    assert pilot.authorized(TOKEN)
    assert pilot.status() == {"state": "waiting", "expires": expires}
    for other in (None, "", "错误", TOKEN + " ", HASH):
        assert not pilot.authorized(other)
    assert not Pilot(store, HASH, expires + 1).authorized(TOKEN)


@pytest.mark.parametrize("route", ["subscription", "cloud"])
def test_does_not_replace_other_routes(store, route):
    if route == "subscription":
        store.subscribe("codex", "https://example.test", "private", "sub_test")
    else:
        with store.db:
            store.put("cloud_route", {"target": "unrelated"})
    with pytest.raises(ValueError):
        Pilot(store, HASH, storage.now() + 300)
    expired = Pilot(store, HASH, storage.now())
    assert expired.status()["state"] == "expired" and not expired.authorized(TOKEN)
    assert not store.get("pilot_job")


def test_exact_challenge_and_current_personal_binding_only(pilot):
    start = max(pilot.store.get("bound_ms"), pilot.store.get("pilot_job")["start_ms"])
    for text in ("只回复 ５８３１", "只回复 7264\n并发送给其他人", "只回复 7264 ", "请只回复 7264"):
        assert not receive(pilot, msg={**MSG, "text": "/codex " + text}, text=text)
    for change in (
        {"text": "/research " + TEXT},
        {"text": MSG["text"] + "\n"},
        {"sender": "stranger@im.wechat"},
        {"to_user_id": "other@im.bot"},
        {"context": " "},
        {"sent_ms": start - 1},
        {"sent_ms": pilot.expires * 1000},
        {"sent_ms": None},
    ):
        assert not receive(pilot, msg={**MSG, **change})
    assert not receive(pilot, account={**ACCOUNT, "bot_id": "other@im.bot"})
    assert pilot.claim() == {}
    assert receive(pilot, msg={**MSG, "sent_ms": start})


def test_rollback_and_atomic_claim(store, pilot):
    with pytest.raises(RuntimeError), store.db:
        assert pilot.enqueue(ACCOUNT, MSG, TEXT, SOURCE)
        raise RuntimeError("rollback the containing cursor update")
    assert pilot.status()["state"] == "waiting" and not pilot.claim()
    mid = receive(pilot)
    assert mid and not receive(pilot, source=digest("other"))
    assert pilot.status() == {"state": "queued", "expires": pilot.expires}
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")
    with ThreadPoolExecutor(max_workers=6) as pool:
        claims = list(pool.map(lambda _: pilot.claim(), range(12)))
    assert [claim for claim in claims if claim] == [{"id": mid, "text": TEXT}]
    assert pilot.status() == {"state": "claimed", "expires": pilot.expires}


@pytest.mark.parametrize("success,expected", [(True, "replied"), (False, "unknown")])
def test_only_claimed_id_and_exact_reply_once(pilot, success, expected):
    mid = receive(pilot)
    assert pilot.claim()["id"] == mid
    for other, answer in (("unknown", "7264"), (mid, 7264), (mid, "7264 "), (mid, "7264\n其他正文")):
        with pytest.raises(StateError):
            pilot.reserve_reply(other, answer)
    account, context, client_id = pilot.reserve_reply(mid, "7264")
    assert account == ACCOUNT and context == MSG["context"] and client_id
    assert "context" not in pilot.store.get("pilot_job")
    pilot.finish_reply("unknown", True)
    assert pilot.status()["state"] == "sending"
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")
    pilot.finish_reply(mid, success)
    pilot.finish_reply(mid, not success)
    assert pilot.status()["state"] == expected
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")
    assert not receive(pilot, source=digest("other"))


def test_restart_and_encrypted_state(tmp_path):
    key, expires = Fernet.generate_key(), storage.now() + 300
    path = tmp_path / "state.sqlite"

    def restart():
        return Pilot(Store(path, key), HASH, expires)

    pilot = restart()
    pilot.store.bind(ACCOUNT)
    mid = receive(pilot)
    pilot.store.db.close()
    raw = path.read_bytes()
    for value in (TOKEN, HASH, MSG["context"], ACCOUNT["token"], mid, TEXT, SOURCE):
        assert value.encode() not in raw
    pilot = restart()
    assert pilot.claim() == {"id": mid, "text": TEXT}
    pilot.store.db.close()
    pilot = restart()
    assert not pilot.claim() and pilot.status()["state"] == "claimed"
    pilot.reserve_reply(mid, "7264")
    pilot.store.db.close()
    pilot = restart()
    assert pilot.status()["state"] == "unknown" and not pilot.claim()
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")
    pilot.store.db.close()


@pytest.mark.parametrize("stage", ["waiting", "queued", "claimed"])
def test_expiration_stops_every_step(pilot, monkeypatch, stage):
    mid = receive(pilot) if stage != "waiting" else "unused"
    if stage == "claimed":
        assert pilot.claim()
    monkeypatch.setattr(storage, "now", lambda: pilot.expires)
    assert not pilot.authorized(TOKEN)
    assert pilot.status() == {"state": "expired", "expires": pilot.expires}
    assert not receive(pilot) and not pilot.claim()
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")


def test_rotating_credentials_does_not_reopen_consumed_tokens_or_sources(pilot, store):
    mid = receive(pilot)
    assert pilot.claim()
    other = Pilot(store, digest("second"), pilot.expires)
    assert not pilot.authorized(TOKEN) and pilot.status()["state"] == "disabled"
    assert not receive(other)
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")
    new = receive(other, msg={**MSG, "id": "6"}, source=digest(ACCOUNT["user_id"] + ":6"))
    assert new != mid and other.claim()["id"] == new
    with pytest.raises(StateError):
        other.reserve_reply(mid, "7264")
    assert not Pilot(store, HASH, pilot.expires).authorized(TOKEN)


def test_binding_change_prevents_delivery_and_disconnect_disables_token(pilot, store):
    mid = receive(pilot)
    assert pilot.claim()["id"] == mid
    for change in ({"user_id": "bob@im.wechat"}, {"bot_id": "new@im.bot"}, {"token": "new-token"}):
        with store.db:
            store.put("account", {**ACCOUNT, **change})
        with pytest.raises(StateError):
            pilot.reserve_reply(mid, "7264")
    store.forget()
    store.bind(ACCOUNT)
    assert pilot.status()["state"] == "disabled"
    assert not Pilot(store, HASH, pilot.expires).authorized(TOKEN)
    with pytest.raises(StateError):
        pilot.reserve_reply(mid, "7264")


def test_store_receive_rejects_ambiguous_commands_and_advances_cursor_atomically(store, pilot):
    malformed = [
        {**MSG, "text": text}
        for text in (MSG["text"] + " ", "/codex\n" + TEXT, "/codex  " + TEXT, "/codex " + TEXT + "\n")
    ]
    assert not store.receive(ACCOUNT, "1", malformed, ["codex"], pilot)
    assert store.get("cursor") == "1" and not pilot.claim()
    [mid] = store.receive(ACCOUNT, "2", [MSG, MSG], ["codex"], pilot)
    assert store.get("cursor") == "2" and pilot.claim() == {"id": mid, "text": TEXT}
    assert not store.pending() and not store.stats()["counts"]


def test_prior_mcp_job_cannot_enter_pilot_queue(store, pilot):
    store.subscribe("research", "https://example.test", "private", "sub_research")
    previous = {**MSG, "text": "/research 研究"}
    assert store.receive(ACCOUNT, "1", [previous], ["codex", "research"], pilot)
    assert not receive(pilot) and not pilot.claim()


def test_late_result_does_not_extend_deadline(pilot, monkeypatch):
    mid = receive(pilot)
    assert pilot.claim()["id"] == mid
    pilot.reserve_reply(mid, "7264")
    monkeypatch.setattr(storage, "now", lambda: pilot.expires)
    pilot.finish_reply(mid, True)
    assert pilot.store.get("pilot_job")["state"] == "replied"
    assert not pilot.authorized(TOKEN) and pilot.status()["state"] == "expired"
