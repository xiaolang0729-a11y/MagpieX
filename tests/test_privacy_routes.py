"""Only synthetic labels and in-memory storage. Never connect a real account."""

from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from gateway.cloud_queue import CloudQueue, reply_text
from gateway.policy import SENSITIVE
from gateway.store import StateError, Store

ACCOUNT = {"user_id": "test@im.wechat", "bot_id": "mock@im.bot"}
ROUTES = ("codex",)
SYNTHETIC = (
    "设备码：样本",
    "密\u200b钥：示例",
    "ＣＯＤＥＸ＿ＴＨＲＥＡＤ＿ＩＤ＝example",
    "CODEX_CLOUD_THREAD_ID=example",
    '"context_token": "example"',
    "bot_token\texample",
    "MAGPIEX_AV_PAIR=example",
    "device_code=example",
)


@pytest.fixture
def store():
    db = Store(":memory:", Fernet.generate_key())
    db.bind(ACCOUNT)
    yield db
    db.db.close()


def receive(store, text, cloud=None, mid="1"):
    msg = {"id": mid, "text": "/codex " + text, "context": "mock", "sender": ACCOUNT["user_id"]}
    return store.receive(ACCOUNT, "next-" + mid, [msg], ROUTES, cloud)


@pytest.mark.parametrize("mode", ["auto", "review", "direct"])
def test_production_modes_discard_private_inputs_before_storage_or_review(store, mode):
    cloud = CloudQueue(
        store,
        SimpleNamespace(thread_id="synthetic"),
        "auto" if mode == "direct" else mode,
        production=True,
        natural=True,
    )
    if mode == "direct":
        cloud.enable_direct()
    for n, sample in enumerate(SYNTHETIC):
        receive(store, sample, cloud, str(n + 1))
    assert cloud.status()["pending"] == []
    assert cloud.status()["counts"] == {"ready": len(SYNTHETIC)}
    for row in store.db.execute("SELECT data FROM cloud_jobs"):
        safe = store.open(row["data"])
        assert "text" not in safe and safe["answer"] == SENSITIVE


@pytest.mark.parametrize("sample", SYNTHETIC)
def test_private_data_cannot_be_forwarded_over_mcp_or_reply_routes(store, sample):
    store.subscribe("codex", "loopback", "fixture", "test")
    assert not receive(store, sample)
    assert store.get("cursor") == "next-1"
    assert store.pending() is None
    assert reply_text(sample) is None
    # A blocked reply must not consume the one permitted send.
    (mid,) = receive(store, "解释一下设备码的用途", mid="2")
    ticket = store.open(store.pending()["data"])["ticket"]
    with pytest.raises(StateError, match="凭据"):
        store.reserve_reply(mid, ticket, sample)
    assert store.reserve_reply(mid, ticket, "请使用自己的设备登录。")


def test_documentation_and_normal_questions_still_pass(store):
    store.subscribe("codex", "loopback", "fixture", "test")
    question = "哪里能找到 CODEX_THREAD_ID 和 MAGPIEX_AV_PAIR？"
    (mid,) = receive(store, question)
    assert reply_text(question) == question
    ticket = store.open(store.pending()["data"])["ticket"]
    assert store.lookup(mid, ticket)[1]["text"] == question


def test_legacy_subscription_receipts_use_current_privacy_rules(store):
    store.subscribe("codex", "loopback", "fixture", "test")
    (mid,) = receive(store, "普通消息")
    data = store.open(store.pending()["data"])
    data["text"] = "device_code=example"
    with store.db:
        store.db.execute("UPDATE jobs SET data=? WHERE id=?", (store.seal(data), mid))
    with pytest.raises(StateError, match="凭据"):
        store.lookup(mid, data["ticket"])


@pytest.mark.parametrize("state", ["review", "queued", "ready"])
def test_legacy_jobs_are_screened_before_review_download_execution_or_send(store, state):
    cloud = CloudQueue(store, SimpleNamespace(thread_id="fixture"), "auto", production=True, natural=True)
    cloud.enable_direct()
    (mid,) = receive(store, "普通消息", cloud)
    data = store.open(store.db.execute("SELECT data FROM cloud_jobs").fetchone()[0])
    data["text"] = "device_code=example"
    data["attachments"] = [{"kind": "image"}]
    if state == "ready":
        data["answer"] = data.pop("text")
    with store.db:
        store.db.execute("UPDATE cloud_jobs SET data=?,state=? WHERE id=?", (store.seal(data), state, mid))
    if state == "review":
        assert cloud.status()["pending"][0]["text"] == SENSITIVE
        cloud.decide(mid, True)
    if state != "ready":
        assert "example" not in cloud.controls.handle(ACCOUNT, {"sender": ACCOUNT["user_id"]}, "排队列表")
        assert cloud.next_attachment(ACCOUNT) is None
    assert cloud.claim() is None
    assert cloud.status()["last_error"] == "unsafe"
    assert store.db.execute("SELECT data FROM cloud_jobs").fetchone()[0] is None
