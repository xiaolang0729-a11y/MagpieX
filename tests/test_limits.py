import time

import pytest
from cryptography.fernet import Fernet

from gateway.app import create_app
from gateway.store import MAX_DELAY, TTL, Store


def test_skip_stale_delivery_keep_dedupe_until_expiry(tmp_path):
    db = Store(tmp_path / "data.db", Fernet.generate_key())
    account = {"user_id": "owner"}
    db.bind(account)
    db.subscribe("codex", "test", "secret", "first")
    msg = {"sender": "owner", "id": "9", "text": "/codex read", "context": "abc"}
    db.receive(account, "1", [msg], ("codex",))
    assert db.pending()
    with db.db:
        db.db.execute("UPDATE jobs SET created=?", (int(time.time()) - MAX_DELAY - 5,))
    assert not db.pending()
    db.cleanup()
    assert db.stats()["counts"] == {"failed": 1}
    assert db.receive(account, "2", [msg], ("codex",)) == []
    with db.db:
        db.db.execute("UPDATE jobs SET created=?", (int(time.time()) - TTL - 5,))
    db.cleanup()
    assert db.stats()["counts"] == {}
    db.db.close()


@pytest.mark.parametrize("agents", ["", "a,,x", "a,a", "a,b c", "admin/a", "wx.A"])
def test_reject_ambiguous_routes(agents):
    with pytest.raises(ValueError):
        create_app({"AGENTS": agents})
