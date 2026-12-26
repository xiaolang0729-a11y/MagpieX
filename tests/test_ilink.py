"""Wire tests. No requests leave the mock transport."""

import asyncio
import base64
import json
import logging

import httpx
import pytest

from gateway.ilink import ILink, ILinkError, PairingError, SessionExpired

BASE = "https://ilinkai.weixin.qq.com"
OWNER = "abc123@im.wechat"
BOT = "deaf456@im.bot"
ACCOUNT = {"status": "confirmed", "bot_id": BOT, "user_id": OWNER, "base_url": BASE, "token": "test-token"}
CONFIRM = {
    "status": "confirmed",
    "bot_token": "test-token",
    "ilink_user_id": OWNER,
    "ilink_bot_id": BOT,
    "baseurl": BASE + "/",
}
ITEM = {"type": 1, "text_item": {"text": "检查订单"}}
TEXT = {
    "message_type": 1,
    "message_state": 2,
    "from_user_id": OWNER,
    "to_user_id": BOT,
    "message_id": 18446744073709551611,
    "item_list": [ITEM],
    "context_token": "reply-token",
}


def run(scenario, *responses):
    requests = []

    def serve(request):
        payload = responses[len(requests)]
        requests.append(request)
        if isinstance(payload, Exception):
            raise payload
        return payload if isinstance(payload, httpx.Response) else httpx.Response(200, json=payload)

    async def main():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(serve),
            follow_redirects=True,
            auth=("other", "service"),
            headers={"Authorization": "Bearer unrelated"},
            params={"unrelated": "yes"},
        ) as client:
            await scenario(ILink(client))

    asyncio.run(main())
    assert len(requests) == len(responses)
    return requests


def test_login_challenge_and_redaction(caplog):
    caplog.set_level(logging.INFO, logger="httpx")

    async def login(api):
        qr = await api.qr()
        assert qr == {"code": "private/?&=#", "url": "test-qr-data"}
        for status in ("wait", "scanned", "need_verifycode"):
            assert await api.status(qr["code"]) == {"status": status}
        assert await api.status(qr["code"], "003926") == ACCOUNT

    first, *checks = run(
        login,
        {"qrcode": "private/?&=#", "qrcode_img_content": "test-qr-data"},
        {"status": "wait"},
        {"status": "scaned"},
        {"status": "need_verifycode"},
        CONFIRM,
    )
    assert first.method == "POST" and str(first.url) == BASE + "/ilink/bot/get_bot_qrcode?bot_type=3"
    assert json.loads(first.content) == {"local_token_list": []}
    assert first.headers["iLink-App-Id"] == "bot"
    assert first.headers["iLink-App-ClientVersion"] == str(0x02040A)
    assert "authorization" not in first.headers
    for request in checks:
        assert request.method == "GET" and "authorization" not in request.headers
        assert request.url.params["qrcode"] == "private/?&=#"
        assert "unrelated" not in request.url.params
    assert checks[-1].url.params["verify_code"] == "003926"
    assert all(s not in caplog.text for s in ("private", "003926", "test-token", "test-qr-data"))


@pytest.mark.parametrize("status", ["expired", "verify_code_blocked", "binded_redirect"])
def test_no_credentials_in_nonconfirming_status(status):
    async def check(api):
        assert await api.status("qr") == {"status": status}

    run(check, {**CONFIRM, "status": status})


def test_confirmation_requiring_pin_does_not_issue_credentials():
    async def check(api):
        assert await api.status("qr") == {"status": "need_verifycode"}
        assert await api.status("qr", "0123") == ACCOUNT

    run(check, {**CONFIRM, "status": "confirmed_but_need_verifycode"}, CONFIRM)


def test_only_fall_back_to_item_id_if_envelope_id_is_absent():
    async def check(api):
        _, messages = await api.poll(ACCOUNT, "")
        assert [msg["id"] for msg in messages] == ["18446744073709551611", "181", "182"]

    run(
        check,
        {
            "msgs": [
                {**TEXT, "item_list": [{**ITEM, "msg_id": "180"}]},
                {**TEXT, "message_id": None, "item_list": [{**ITEM, "msg_id": 181}]},
                {**TEXT, "message_id": "", "item_list": [{**ITEM, "msg_id": "182"}]},
                {**TEXT, "message_id": None, "item_list": [{**ITEM, "msg_id": "invalid"}]},
            ]
        },
    )


def test_skip_stale_commands_without_stalling_cursor(monkeypatch):
    now = 1_800_000_000_000
    monkeypatch.setattr("gateway.ilink.time_ns", lambda: now * 1_000_000)

    async def check(api):
        cursor, messages = await api.poll(ACCOUNT, "")
        assert cursor == "advanced"
        assert [msg["id"] for msg in messages] == ["101", "102", "103"]

    run(
        check,
        {
            "get_updates_buf": "advanced",
            "msgs": [
                {**TEXT, "message_id": 101},
                {**TEXT, "message_id": 102, "create_time_ms": str(now - 600_000)},
                {**TEXT, "message_id": 103, "item_list": [{**ITEM, "create_time_ms": now - 1}]},
                {**TEXT, "message_id": 104, "create_time_ms": now - 600_001, "update_time_ms": now},
                {**TEXT, "message_id": 105, "item_list": [{**ITEM, "create_time_ms": str(now - 700_000)}]},
                {**TEXT, "message_id": 106, "create_time_ms": "malformed"},
            ],
        },
    )


def test_region_applies_to_matching_qr_only():
    async def check(api):
        assert await api.status("a") == {"status": "scanned"}
        assert await api.status("b") == {"status": "wait"}
        await api.status("a")

    requests = run(
        check,
        {"status": "scaned_but_redirect", "redirect_host": "szilinkai.weixin.qq.com"},
        {"status": "wait"},
        CONFIRM,
    )
    assert [r.url.host for r in requests] == ["ilinkai.weixin.qq.com"] * 2 + ["szilinkai.weixin.qq.com"]


@pytest.mark.parametrize("missing", [{}, {"redirect_host": None}, {"redirect_host": ""}])
def test_missing_region_keeps_current_trusted_origin(missing):
    async def check(api):
        for _ in range(3):
            assert await api.status("qr") == {"status": "scanned"}
        assert await api.status("qr") == ACCOUNT

    redirect = {"status": "scaned_but_redirect"}
    region = "szilinkai.weixin.qq.com"
    requests = run(
        check,
        {**redirect, **missing},
        {**redirect, "redirect_host": region},
        {**redirect, **missing},
        CONFIRM,
    )
    assert [r.url.host for r in requests] == ["ilinkai.weixin.qq.com"] * 2 + [region] * 2


@pytest.mark.parametrize(
    "invalid,reason",
    [
        ({"ilink_user_id": None}, "identity_error"),
        ({"ilink_user_id": "group@chatroom"}, "identity_error"),
        ({"ilink_bot_id": ""}, "identity_error"),
        ({"ilink_bot_id": OWNER}, "identity_error"),
        ({"bot_token": " "}, "missing_token"),
        ({"bot_token": None}, "missing_token"),
        ({"baseurl": "https://ilinkai.weixin.qq.com.attacker.example"}, "invalid_host"),
        ({"baseurl": "https://ilinkai.weixin.qq.com@attacker.example"}, "invalid_host"),
        ({"baseurl": "http://ilinkai.weixin.qq.com"}, "invalid_host"),
        ({"baseurl": BASE + ":8443"}, "invalid_host"),
        ({"baseurl": BASE + "/unsafe/path"}, "invalid_host"),
        ({"baseurl": BASE + "?q=unsafe"}, "invalid_host"),
        ({"status": "scaned_but_redirect", "redirect_host": "attacker.example"}, "invalid_host"),
        ({"status": "scaned_but_redirect", "redirect_host": ["invalid"]}, "invalid_host"),
    ],
)
def test_unverified_login_fails_closed(invalid, reason):
    async def check(api):
        with pytest.raises(PairingError) as caught:
            await api.status("qr")
        assert str(caught.value) == caught.value.reason == reason

    run(check, {**CONFIRM, **invalid})


@pytest.mark.parametrize(
    "response,reason",
    [
        (httpx.ConnectError("private"), "network_error"),
        (httpx.ConnectTimeout("private"), "network_error"),
        (httpx.RemoteProtocolError("private"), "network_error"),
        (httpx.LocalProtocolError("private"), "invalid_response"),
        (httpx.Response(500, text="private"), "network_error"),
        (httpx.Response(524), "network_error"),
        (httpx.Response(307, headers={"Location": "https://private.example"}), "invalid_response"),
        (httpx.Response(403, text="private"), "invalid_response"),
        (httpx.Response(200, text="private"), "invalid_response"),
        ({"ret": -14, "status": "wait"}, "invalid_response"),
        ({"errcode": 404, "errmsg": "private"}, "invalid_response"),
        ({"status": "private"}, "invalid_response"),
        ({"status": []}, "invalid_response"),
        ([], "invalid_response"),
    ],
)
def test_status_classifies_errors_without_exposing_input_or_response(response, reason, caplog):
    caplog.set_level(logging.INFO, logger="httpx")

    async def check(api):
        with pytest.raises(PairingError) as caught:
            await api.status("private-qr", "003926")
        assert str(caught.value) == caught.value.reason == reason
        assert not any(value in caplog.text for value in ("private", "003926"))

    run(check, response)


def test_invalid_pairing_input_is_rejected_before_contacting_provider():
    async def check(api):
        for qr, pin in (("", None), ("qr", "not-digits"), ("qr", "0" * 17)):
            with pytest.raises(PairingError, match="^invalid_response$"):
                await api.status(qr, pin)

    run(check)


def test_retryable_failure_does_not_change_region_or_other_endpoint_contracts():
    async def check(api):
        assert await api.status("qr") == {"status": "scanned"}
        with pytest.raises(PairingError, match="^network_error$"):
            await api.status("qr")
        assert await api.status("qr") == ACCOUNT
        with pytest.raises(ILinkError) as failure:
            await api.qr()
        assert not isinstance(failure.value, PairingError)

    requests = run(
        check,
        {"status": "scaned_but_redirect", "redirect_host": "szilinkai.weixin.qq.com"},
        httpx.Response(503),
        CONFIRM,
        httpx.ConnectError("private"),
    )
    assert requests[1].url.host == requests[2].url.host == "szilinkai.weixin.qq.com"


def test_poll_and_reply_wire_format():
    async def exchange(api):
        cursor, messages = await api.poll(ACCOUNT, "older")
        assert cursor == "newer"
        assert messages == [
            {
                "id": str(TEXT["message_id"]),
                "sender": OWNER,
                "context": "reply-token",
                "text": "检查订单",
            }
        ]
        await api.send(ACCOUNT, OWNER, messages[0]["context"], "检查完成", "reply-id")

    invalid = [
        {"from_user_id": "someone@im.wechat"},
        {"to_user_id": "other@im.bot"},
        {"group_id": "group"},
        {"message_type": 2},
        {"delete_time_ms": 1000},
        {"message_state": 1},
        {"context_token": ""},
        {"message_id": None},
        {"item_list": [ITEM, ITEM]},
        {"item_list": [{**ITEM, "ref_msg": {"message_item": ITEM}}]},
        {"item_list": [{"type": 3, "voice_item": {"text": "转写"}}]},
        {"item_list": [{**ITEM, "is_completed": False}]},
        {"item_list": [None]},
    ]
    batch = [None, *[{**TEXT, **change} for change in invalid], TEXT]
    poll, send = run(exchange, {"ret": 0, "get_updates_buf": "newer", "msgs": batch}, {"ret": 0})
    for request in (poll, send):
        assert request.method == "POST"
        assert request.headers["AuthorizationType"] == "ilink_bot_token"
        assert request.headers["Authorization"] == "Bearer test-token"
        assert 0 <= int(base64.b64decode(request.headers["X-WECHAT-UIN"])) < 2**32
        assert json.loads(request.content)["base_info"]["channel_version"] == "2.4.10"
    assert str(poll.url) == BASE + "/ilink/bot/getupdates"
    assert json.loads(poll.content)["get_updates_buf"] == "older"
    assert str(send.url) == BASE + "/ilink/bot/sendmessage"
    assert json.loads(send.content)["msg"] == {
        "from_user_id": "",
        "to_user_id": OWNER,
        "client_id": "reply-id",
        "message_type": 2,
        "message_state": 2,
        "context_token": "reply-token",
        "item_list": [{"type": 1, "text_item": {"text": "检查完成"}}],
    }


def test_no_leak_from_stored_bad_account_or_recipient():
    async def check(api):
        with pytest.raises(ILinkError):
            await api.poll({**ACCOUNT, "base_url": "https://evil.example"}, "")
        with pytest.raises(ILinkError):
            await api.send(ACCOUNT, "someone@im.wechat", "reply-token", "hello", "id")
        with pytest.raises(ILinkError):
            await api.send(ACCOUNT, OWNER, "", "hello", "id")

    run(check)


def test_long_poll_timeouts_preserve_cursor_and_never_fake_send_success():
    async def check(api):
        assert await api.status("qr") == {"status": "wait"}
        assert await api.poll(ACCOUNT, "keep") == ("keep", [])
        assert await api.poll(ACCOUNT, "keep") == ("keep", [])
        with pytest.raises(ILinkError):
            await api.send(ACCOUNT, OWNER, "reply-token", "hello", "id")

    run(
        check,
        httpx.ReadTimeout("slow"),
        httpx.ReadTimeout("slow"),
        {"get_updates_buf": ""},
        httpx.ReadTimeout("slow"),
    )


@pytest.mark.parametrize(
    "response, error",
    [
        ({"ret": -14}, SessionExpired),
        ({"ret": 0, "errcode": -14}, SessionExpired),
        (httpx.Response(401), SessionExpired),
        (httpx.Response(307, headers={"Location": "https://evil.example"}), ILinkError),
        ({"ret": 400, "errmsg": "private"}, ILinkError),
        (httpx.Response(200, text="private"), ILinkError),
        (httpx.ConnectError("private"), ILinkError),
    ],
)
def test_failures_do_not_echo_details_or_follow_redirects(response, error):
    async def check(api):
        with pytest.raises(error) as caught:
            await api.send(ACCOUNT, OWNER, "reply-token", "hello", "id")
        assert "private" not in str(caught.value)

    run(check, response)
