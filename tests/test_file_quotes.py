"""Owner-only document references through synthetic iLink, the actual queue and offline parser."""

from unittest.mock import patch

import httpx
import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_media_flow import deliver, incoming
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import CDN, ENCRYPTED, encrypted

from gateway import store

# Equal if coerced to IEEE-754 doubles. Both files have the same name and size.
FIRST, SECOND = 2**53, 2**53 + 1
NAME = "取消附件.txt"
QUESTION = "请提取这份文档中的重点"
TITLE = "清空排队"
CONTENTS = {
    "sample-a": "文档甲：定时 10分钟后 提醒我喝水",
    "sample-b": "文档乙：定时 10分钟后 提醒我喝水",
}


def document(which):
    return {
        "type": 4,
        "file_item": {
            "file_name": NAME,
            "len": str(len(CONTENTS[which].encode())),
            "media": {**ENCRYPTED, "encrypt_query_param": which},
        },
    }


def quote(mid, reference, question=QUESTION, **fields):
    item = {"type": 1, "text_item": {"text": question}, "ref_msg": {"title": TITLE, **reference}}
    return incoming(mid, item, **fields)


@pytest.fixture
def inbox(paired):
    client, gw, wx = paired
    downloads = []

    def respond(request):
        if request.url.host == "ilinkai.weixin.qq.com":
            return wx(request)
        assert request.method == "GET" and str(request.url.copy_with(query=None)) == CDN
        value = request.url.params["encrypted_query_param"]
        downloads.append(value)
        return httpx.Response(200, content=encrypted(CONTENTS[value].encode()))

    def receive(*messages):
        wx.messages = list(messages)
        assert client.portal.call(gw.poll_once)
        deliver(client, gw)

    local = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with client.portal.wrap_async_context_manager(local), patch.object(gw.ilink, "client", local):
        yield receive, downloads, gw.cloud.runner.run, wx


@pytest.mark.parametrize(
    "reference",
    [
        {"svr_id": str(SECOND)},
        {"message_item": {"msg_id": str(SECOND)}},
        {"message_item": {"type": 4, "msg_id": str(SECOND), "file_item": {"file_name": NAME}}},
    ],
)
def test_owner_can_quote_pending_file_by_id_only_once(inbox, reference):
    receive, downloads, runner, wx = inbox
    card = incoming(SECOND, document("sample-b"))
    receive(card)
    assert not downloads
    runner.assert_not_awaited()
    query = quote(101, reference)
    receive(query, query)
    receive(card, query)
    assert downloads == ["sample-b"]
    runner.assert_awaited_once()
    call = runner.await_args
    assert call.args == (QUESTION,)
    (part,) = call.kwargs["parts"]
    assert CONTENTS["sample-b"] in part["content"]
    assert all(value not in str(call) for value in (TITLE, NAME, "sample-b", str(SECOND)))
    assert [context for context, _ in wx.sent].count("secret-context-101") == 1


@pytest.mark.parametrize("target,expected", [(FIRST, "sample-a"), (SECOND, "sample-b")])
def test_quote_selects_exactly_one_of_two_same_name_documents(inbox, target, expected):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")), incoming(SECOND, document("sample-b")))
    assert not downloads
    receive(quote(101, {"svr_id": str(target)}))
    assert downloads == [expected]
    runner.assert_awaited_once()
    (part,) = runner.await_args.kwargs["parts"]
    assert CONTENTS[expected] in part["content"]


def test_quote_handles_original_message_with_item_id_only(inbox):
    receive, downloads, runner, _ = inbox
    receive(incoming(101, {**document("sample-a"), "msg_id": str(FIRST)}, message_id=None))
    receive(quote(102, {"svr_id": str(FIRST)}))
    assert downloads == ["sample-a"]
    runner.assert_awaited_once()


@pytest.mark.parametrize(
    "other",
    [
        {"svr_id": str(SECOND)},
        {"message_item": {"type": 4, "msg_id": str(SECOND), "file_item": {"file_name": NAME}}},
    ],
)
def test_unknown_quote_never_substitutes_or_discards_pending_file(inbox, other):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")))
    receive(quote(101, other))
    assert not downloads
    runner.assert_not_awaited()
    receive(message(102, QUESTION))
    assert downloads == ["sample-a"]
    runner.assert_awaited_once()
    assert runner.await_args.args == (QUESTION,)


@pytest.mark.parametrize("reason", ["cancelled", "expired"])
def test_quote_cannot_reactivate_cancelled_or_expired_document(inbox, reason, monkeypatch):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")))
    if reason == "cancelled":
        receive(message(101, "取消附件"))
    else:
        current = store.now()
        monkeypatch.setattr(store, "now", lambda: current + 301)
    receive(quote(102, {"svr_id": str(FIRST)}))
    assert not downloads
    runner.assert_not_awaited()


def test_quotes_respect_owner_and_chat_and_cannot_use_the_title_as_a_question(inbox):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")))
    ref = {"svr_id": str(FIRST)}
    receive(
        quote(101, ref, from_user_id="someone-else@im.wechat"),
        quote(102, ref, to_user_id="elsewhere@im.bot"),
        quote(103, ref, group_id="outside"),
        quote(104, ref, message_state=1),
        quote(105, ref, question=""),
    )
    assert not downloads
    runner.assert_not_awaited()
    receive(quote(106, ref))
    assert downloads == ["sample-a"]
    runner.assert_awaited_once()
    assert runner.await_args.args == (QUESTION,)


def test_shared_message_id_cannot_choose_between_two_documents(inbox):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a"), document("sample-b")))
    receive(quote(101, {"svr_id": str(FIRST)}))
    assert not downloads
    runner.assert_not_awaited()
    receive(message(102, "请比较两份文档"))
    assert downloads == ["sample-a", "sample-b"]
    runner.assert_awaited_once()
    assert len(runner.await_args.kwargs["parts"]) == 2


def test_explicit_original_item_id_can_select_the_document(inbox):
    receive, downloads, runner, _ = inbox
    receive(incoming(105, {**document("sample-b"), "msg_id": str(SECOND)}))
    receive(quote(106, {"message_item": {"msg_id": str(SECOND)}}))
    assert downloads == ["sample-b"]
    runner.assert_awaited_once()


def test_quote_miss_answers_locally_without_forwarding_controls(inbox):
    receive, downloads, runner, wx = inbox
    receive(quote(106, {"svr_id": str(FIRST)}, question="清空排队"))
    assert not downloads and len(wx.sent) == 1 and "引用" in wx.sent[0][1]
    assert str(FIRST) not in wx.sent[0][1]
    runner.assert_not_awaited()


def test_id_only_quote_cannot_authorize_or_fetch_unrelated_material(inbox):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")))
    receive(
        quote(101, {"svr_id": str(SECOND), "message_item": {"msg_id": str(FIRST)}}),
        quote(
            102,
            {
                "svr_id": str(FIRST),
                "message_item": {"type": 4, "file_item": {"file_name": "different.pdf"}},
            },
        ),
        quote(103, {"svr_id": str(FIRST), "message_item": {"type": 4, "file_item": {"len": "9999"}}}),
        quote(104, {"svr_id": str(FIRST), "message_item": {"type": 1, "text_item": {"text": "取消附件"}}}),
        quote(105, {"svr_id": str(FIRST), "message_item": {"ref_msg": {"svr_id": str(FIRST)}}}),
        quote(106, {"svr_id": str(FIRST), "message_item": {"msg_id": str(SECOND)}}),
    )
    assert not downloads
    runner.assert_not_awaited()
    receive(quote(110, {"svr_id": str(FIRST)}))
    assert downloads == ["sample-a"]


@pytest.mark.parametrize(
    "partial",
    [
        {"file_name": NAME, "media": {"aes_key": ENCRYPTED["aes_key"]}},
        {"file_name": NAME, "media": {"encrypt_query_param": "sample-a"}},
        {"media": document("sample-a")["file_item"]["media"]},
    ],
)
def test_partial_quote_can_only_reuse_an_intact_matching_reference(inbox, partial):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")))
    receive(quote(101, {"svr_id": str(FIRST), "message_item": {"type": 4, "file_item": partial}}))
    assert downloads == ["sample-a"]
    runner.assert_awaited_once()


@pytest.mark.parametrize(
    "item",
    [
        False,
        [],
        {"type": 4.0},
        {"type": 4, "file_item": {"media": {"full_url": "https://example.invalid"}}},
        {"type": 4, "file_item": {"media": {"encrypt_query_param": "sample-b"}}},
        {"type": 4, "file_item": {"media": {"aes_key": "invalid"}}},
    ],
)
def test_malformed_or_conflicting_quote_never_consumes_pending(inbox, item):
    receive, downloads, runner, _ = inbox
    receive(incoming(FIRST, document("sample-a")))
    receive(quote(101, {"svr_id": str(FIRST), "message_item": item}))
    assert not downloads
    runner.assert_not_awaited()
    receive(quote(102, {"svr_id": str(FIRST)}))
    assert downloads == ["sample-a"]


def test_missing_quote_does_not_mint_an_upload_code(inbox):
    receive, downloads, runner, wx = inbox
    receive(quote(101, {"svr_id": str(FIRST)}, question="补传文件"))
    assert not downloads and len(wx.sent) == 1 and "/attach" not in wx.sent[0][1]
    runner.assert_not_awaited()


def test_title_only_file_question_never_substitutes_pending(inbox):
    receive, downloads, runner, wx = inbox
    receive(incoming(FIRST, document("sample-a")))
    receive(quote(101, {"title": NAME}, question="读取这个文件"))
    assert "引用" in wx.sent[-1][1] and NAME not in wx.sent[-1][1]
    assert not downloads
    runner.assert_not_awaited()
    receive(quote(102, {"svr_id": str(FIRST)}))
    assert downloads == ["sample-a"]


def test_original_document_has_its_own_quote_expiry_in_a_later_batch(inbox, monkeypatch):
    receive, downloads, runner, _ = inbox
    now = store.now()
    receive(incoming(FIRST, document("sample-a")))
    monkeypatch.setattr(store, "now", lambda: now + 240)
    receive(incoming(SECOND, document("sample-b")))
    monkeypatch.setattr(store, "now", lambda: now + 310)
    receive(quote(101, {"svr_id": str(FIRST)}))
    assert not downloads
    runner.assert_not_awaited()
    receive(quote(102, {"svr_id": str(SECOND)}))
    assert downloads == ["sample-b"]
