"""Offline iLink progress wire tests with a disposable mock client."""

import asyncio
import json
import logging
from uuid import UUID

import httpx
import pytest
from test_ilink import ACCOUNT, BASE, OWNER, run

from gateway.ilink import ILink, ILinkError

CONTEXT = "mock-private-context"
TICKET = "mock-private-ticket+/=="
RUN = "ec4bef20-68c5-4d97-b435-e19343700245"
BASE_INFO = {"channel_version": "2.4.10", "bot_agent": "WechatGateway/1.0"}


def test_typing_wire_contract_no_logging_or_config_cache(caplog):
    caplog.set_level(logging.INFO, logger="httpx")

    async def scenario(api):
        ticket = await api.typing_ticket(ACCOUNT, CONTEXT)
        assert ticket == TICKET
        assert await api.typing(ACCOUNT, ticket, True) is True
        assert await api.typing(ACCOUNT, ticket, False) is True
        assert await api.typing_ticket(ACCOUNT, "another") is None

    config, start, stop, next_config = run(
        scenario,
        {"ret": 0, "typing_ticket": TICKET},
        httpx.Response(204),
        httpx.Response(200, text=""),
        {"ret": 0},
    )
    for req in (config, start, stop, next_config):
        assert req.method == "POST"
        assert req.headers["Authorization"] == "Bearer test-token"
        assert req.headers["AuthorizationType"] == "ilink_bot_token"
        assert not req.url.query
    assert str(config.url) == str(next_config.url) == BASE + "/ilink/bot/getconfig"
    assert json.loads(config.content) == {
        "ilink_user_id": OWNER,
        "context_token": CONTEXT,
        "base_info": BASE_INFO,
    }
    for status, req in enumerate((start, stop), 1):
        assert str(req.url) == BASE + "/ilink/bot/sendtyping"
        assert json.loads(req.content) == {
            "ilink_user_id": OWNER,
            "typing_ticket": TICKET,
            "status": status,
            "base_info": BASE_INFO,
        }
    assert all(value not in caplog.text for value in (CONTEXT, TICKET, OWNER, "test-token"))


@pytest.mark.parametrize("ticket", [None, "", " ", "with\ncontrols", {}, "x" * 8193])
def test_bad_ticket_skips_indicator(ticket):
    async def scenario(api):
        assert await api.typing_ticket(ACCOUNT, CONTEXT) is None
        assert await api.typing(ACCOUNT, ticket, True) is False

    run(scenario, {"ret": 0, "typing_ticket": ticket})


def test_typing_cannot_be_redirected_or_sent_with_invalid_fields():
    async def scenario(api):
        for bad in (
            {"user_id": "group@chatroom"},
            {"bot_id": OWNER},
            {"token": ""},
            {"base_url": "https://unrelated.example"},
        ):
            account = {**ACCOUNT, **bad}
            assert await api.typing_ticket(account, CONTEXT) is None
            await api.typing(account, TICKET, True)
        assert await api.typing_ticket(ACCOUNT, "") is None
        await api.typing(ACCOUNT, TICKET, 1)

    run(scenario)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectTimeout("private"),
        httpx.Response(307, headers={"Location": "https://unrelated.example"}),
        httpx.Response(401),
        httpx.Response(503),
        httpx.Response(200, text="private"),
        {"ret": -14, "errmsg": "private", "typing_ticket": TICKET},
    ],
)
def test_typing_failures_do_not_retry_or_interfere_with_reply(failure):
    async def scenario(api):
        assert await api.typing_ticket(ACCOUNT, CONTEXT) is None
        assert await api.typing(ACCOUNT, TICKET, True) is False
        await api.send(ACCOUNT, OWNER, CONTEXT, "完成", "reply-id")

    *_, final = run(scenario, failure, failure, {"ret": 0})
    assert final.url.path == "/ilink/bot/sendmessage"
    assert "run_id" not in json.loads(final.content)["msg"]
    assert TICKET.encode() not in final.content


def test_empty_response_only_accepted_for_sendtyping():
    async def scenario(api):
        await api._request("sendtyping", body={})
        for endpoint in ("getconfig", "sendmessage", "getupdates"):
            with pytest.raises(ILinkError):
                await api._request(endpoint, body={})

    run(scenario, *(httpx.Response(204) for _ in range(4)))


def test_typing_is_time_bounded_but_external_cancellation_propagates(monkeypatch):
    async def scenario():
        entered = asyncio.Event()

        async def serve(request):
            entered.set()
            await asyncio.Event().wait()

        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            api = ILink(client)
            job = asyncio.create_task(api.typing(ACCOUNT, TICKET, True))
            await entered.wait()
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            monkeypatch.setattr("gateway.ilink._TYPING_TIMEOUT", 0.01)
            assert await api.typing_ticket(ACCOUNT, CONTEXT) is None
            assert await api.typing(ACCOUNT, TICKET, False) is False

    asyncio.run(scenario())


def test_optional_run_id_shared_across_status_and_final_only():
    async def scenario(api):
        await api.send(ACCOUNT, OWNER, CONTEXT, "处理中", "progress", run_id=RUN)
        await api.send(ACCOUNT, OWNER, CONTEXT, "完成", "reply", run_id=RUN)

    progress, reply = run(scenario, {"ret": 0}, {"ret": 0})
    for request, text, client_id in ((progress, "处理中", "progress"), (reply, "完成", "reply")):
        assert json.loads(request.content) == {
            "base_info": BASE_INFO,
            "msg": {
                "from_user_id": "",
                "to_user_id": OWNER,
                "client_id": client_id,
                "context_token": CONTEXT,
                "run_id": RUN,
                "message_type": 2,
                "message_state": 2,
                "item_list": [{"type": 1, "text_item": {"text": text}}],
            },
        }


def test_run_id_requires_exact_canonical_uuid_and_never_changes_recipient():
    async def scenario(api):
        for invalid in ("", "private", UUID(RUN), RUN.upper(), RUN.replace("-", ""), "z" * 36):
            with pytest.raises(ILinkError, match="Invalid iLink run identifier"):
                await api.send(ACCOUNT, OWNER, CONTEXT, "完成", "reply", run_id=invalid)
        with pytest.raises(ILinkError, match="Recipient"):
            await api.send(ACCOUNT, "other@im.wechat", CONTEXT, "完成", "reply", run_id=RUN)

    run(scenario)
