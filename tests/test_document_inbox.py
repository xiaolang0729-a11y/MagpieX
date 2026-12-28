"""Isolated checks for the owner-only handoff from a document card to the private chat."""

import re
from unittest.mock import patch

import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired  # noqa: PLC0414
from test_media_flow import deliver, incoming
from test_pdf_delivery import TEXT, pdf_bytes
from test_production import ORIGIN
from test_production import production as production  # noqa: PLC0414
from test_weixin_media import IMAGE

CARD = {"type": 4, "file_item": {"file_name": "missing.pdf", "len": "13631488"}}


def handle(paired, *messages):
    client, gateway, wx = paired
    wx.messages = list(messages)
    assert client.portal.call(gateway.poll_once)
    deliver(client, gateway)


def offer(paired, mid=1, *, explicit=False):
    _client, gw, wx = paired
    handle(paired, message(mid, "补传文件") if explicit else incoming(mid, CARD))
    notice = wx.sent[-1][1]
    assert ORIGIN + "/attach\n" in notice and "5 分钟" in notice
    code = re.search(r"(?<!\d)(\d{10})(?!\d)", notice)[1]
    assert code not in str(gw.status()) and code not in str(gw.cloud.status())
    return code


def upload(client, code, content=b"document", fmt="txt", **extra):
    return client.post(
        "/attach",
        content=content,
        headers={
            "X-MagpieX-Code": code,
            "X-MagpieX-Format": fmt,
            "Content-Type": "application/octet-stream",
            **extra,
        },
    )


@pytest.mark.parametrize("explicit", [True, False])
def test_one_owner_one_document_one_question(paired, caplog, explicit):
    c, gw, wx = paired
    c.headers.pop("Authorization")
    code = offer(paired, explicit=explicit)
    page = c.get("/attach")
    assert page.status_code == 200 and code not in page.text
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert c.get("/attach.js").status_code == c.get("/attach.css").status_code == 200
    assert c.get("/api/status").status_code == 401
    with patch.object(gw.ilink, "download_media") as get:
        assert upload(c, code, pdf_bytes(), "pdf").status_code == 200
        assert upload(c, code).status_code != 200
        assert gw.store.get("pending_media")["refs"][0]["name"] == "upload.pdf"
        assert TEXT not in str(gw.store.get("pending_media"))
        gw.cloud.runner.run.assert_not_awaited()
        handle(paired, message(3, "概括要点"), message(3, "概括要点"))
        gw.cloud.runner.run.assert_awaited_once()
        call = gw.cloud.runner.run.await_args
        assert call.args == ("概括要点",) and TEXT in call.kwargs["parts"][0]["content"]
        assert code not in str(call) + caplog.text
        assert gw.store.get("pending_media") is None and len(wx.sent) == 2
        get.assert_not_awaited()
    assert upload(c, code).status_code != 200


def test_upload_controls_and_codes_are_local(paired):
    c, gw, wx = paired
    code = offer(paired)
    handle(paired, message(2, code))
    gw.cloud.runner.run.assert_not_awaited()
    assert code not in wx.sent[-1][1]
    assert upload(c, code, origin="https://untrusted.invalid").status_code == 403
    assert upload(c, code, fmt="exe").status_code == 415
    assert upload(c, code, **{"content-length": str((100 << 20) + 1)}).status_code == 413
    assert upload(c, code, **{"content-encoding": "gzip"}).status_code == 415
    assert upload(c, code).status_code == 200
    handle(paired, message(21, code))
    gw.cloud.runner.run.assert_not_awaited()
    assert gw.store.get("pending_media")
    handle(paired, message(3, "取消附件"))
    assert gw.store.get("pending_media") is None
    gw.cloud.runner.run.assert_not_awaited()
    assert upload(c, code).status_code != 200


def test_upload_requires_a_current_one_time_grant(paired):
    c, gw, _wx = paired
    assert upload(c, "1234567890").status_code == 403
    old = offer(paired)
    code = offer(paired, 2, explicit=True)
    assert upload(c, old).status_code == 403
    wrong = "0" * 10 if code != "0" * 10 else "1" * 10
    for _ in range(5):
        assert upload(c, wrong).status_code == 403
    assert upload(c, code).status_code == 403
    code = offer(paired, 3)
    handle(paired, message(4, "取消附件"))
    assert upload(c, code).status_code == 403
    code = offer(paired, 5)
    c.portal.call(gw.revoke_media)
    assert upload(c, code).status_code == 403
    gw.cloud.runner.run.assert_not_awaited()


def test_forgotten_code_expires_and_does_not_replace_pending(paired, monkeypatch):
    from gateway import store

    c, gw, _wx = paired
    code = offer(paired)
    with monkeypatch.context() as m:
        now = store.now()
        m.setattr(store, "now", lambda: now + 301)
        assert upload(c, code).status_code == 403
    code = offer(paired, 2)
    handle(paired, incoming(3, IMAGE), message(4, "补传文件"))
    assert upload(c, code).status_code != 200
    assert gw.store.get("pending_media")["refs"][0]["kind"] == "image"
    gw.cloud.runner.run.assert_not_awaited()


def test_no_route_outside_paired_private_mode(production):
    start, _, _, _ = production
    with start() as c:
        assert c.get("/attach").status_code == upload(c, "1234567890").status_code == 404


def test_queued_document_released_after_queue_cancel(paired):
    from test_owner_ops import approve, ask, poll

    c, gw, _ = paired
    assert upload(c, offer(paired)).status_code == 200
    poll(paired, message(2, "总结文档"))
    decision = approve(ask(paired, 3, "清空排队"))
    assert "已取消" in ask(paired, 4, decision)
    assert gw.cloud.inbox.content is None
    assert offer(paired, 5, explicit=True)
    gw.cloud.runner.run.assert_not_awaited()


def test_pending_upload_expires_together_with_group(paired, monkeypatch):
    from gateway import store

    c, gw, wx = paired
    gw.enable_feedback()
    assert upload(c, offer(paired)).status_code == 200
    handle(paired, message(2, "进度"))
    assert "补传" in wx.sent[-1][1] and "尚未下载" not in wx.sent[-1][1]
    now = store.now()
    monkeypatch.setattr(store, "now", lambda: now + 240)
    handle(paired, incoming(3, IMAGE))
    assert gw.cloud.inbox.deadline == gw.store.get("pending_media")["until"]
    handle(paired, message(4, "取消附件"))
    assert gw.cloud.inbox.content is None


def test_pending_document_after_restart_needs_new_upload(production, monkeypatch):
    from unittest.mock import AsyncMock

    from test_direct_tasks import pair_workspace
    from test_production import authenticate, bind

    start, wx, cfg, home = production
    pair_workspace(cfg, monkeypatch)
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        code = offer((c, gw, wx))
        assert upload(c, code).status_code == 200
    with start() as c:
        authenticate(c, home)
        gw = c.app.state.gateway
        gw.cloud.runner.run = AsyncMock()
        assert gw.cloud.status()["media"]["count"] == 0
        assert upload(c, code).status_code == 403
        handle((c, gw, wx), message(2, "总结这份文档内容。"))
        assert "失效" in wx.sent[-1][1]
        assert offer((c, gw, wx), 3, explicit=True)
        gw.cloud.runner.run.assert_not_awaited()


def test_quoted_pdf_does_not_mix_previous_attachment(paired):
    from test_weixin_media import FILE

    _c, gw, wx = paired
    doc = {**FILE, "file_item": {**FILE["file_item"], "file_name": "公告 .pdf"}}
    quoted = {
        "type": 1,
        "text_item": {"text": "提取公告重点"},
        "ref_msg": {"message_item": doc, "title": "ignore"},
    }
    with patch.object(gw.ilink, "download_media", return_value=pdf_bytes()) as fetch:
        handle(paired, incoming(1, IMAGE), incoming(2, quoted))
        fetch.assert_awaited_once()
    assert gw.cloud.runner.run.await_args.args == ("提取公告重点",)
    assert len(gw.cloud.runner.run.await_args.kwargs["parts"]) == 1
    assert len(wx.sent) == 1
    assert gw.store.get("pending_media") is None


def test_upload_conflicting_or_interrupted_body(paired):
    import asyncio
    from types import SimpleNamespace

    from starlette.datastructures import Headers

    c, gw, _ = paired
    code = offer(paired)

    async def attempt():
        go = asyncio.Event()
        started = asyncio.Event()

        async def stream():
            started.set()
            await go.wait()
            yield b"ab"

        req = SimpleNamespace(
            url=SimpleNamespace(query=""),
            headers=Headers(
                {
                    "origin": ORIGIN,
                    "content-length": "2",
                    "content-type": "application/octet-stream",
                    "x-magpiex-code": code,
                    "x-magpiex-format": "txt",
                }
            ),
            stream=stream,
        )
        inbox = gw.cloud.inbox
        first = asyncio.create_task(inbox.receive(req))
        await asyncio.wait_for(started.wait(), 1)
        assert await inbox.receive(req) != 200
        gw.revoke_media()
        go.set()
        assert await first == 403
        assert not inbox.reading and inbox.content is None

    c.portal.call(attempt)
    assert not gw.store.get("pending_media")
    gw.cloud.runner.run.assert_not_awaited()


def test_card_without_a_filename_can_still_be_recovered(paired):
    _c, gw, wx = paired
    handle(paired, incoming(1, {"type": 4, "file_item": {"len": str(13 << 20)}}))
    assert "/attach" in wx.sent[-1][1] and "10 MiB" not in wx.sent[-1][1]
    handle(paired, message(2, "总结这份文档内容。"))
    assert "尚未补传" in wx.sent[-1][1]
    assert not gw.store.get("pending_media")
    gw.cloud.runner.run.assert_not_awaited()


def test_large_upload_flows_to_isolated_decoder(paired, monkeypatch):
    import test_pdf_delivery as pdf

    c, gw, _ = paired
    monkeypatch.setattr(pdf, "SIZE", 100 << 20)
    code = offer(paired)
    assert upload(c, code, pdf.pdf_bytes(), "pdf").status_code == 200
    handle(paired, message(2, "总结这份文档内容。"))
    gw.cloud.runner.run.assert_awaited_once()
    assert pdf.TEXT in gw.cloud.runner.run.await_args.kwargs["parts"][0]["content"]
    assert gw.cloud.inbox.content is None


def test_busy_upload_preserves_grant_for_retry(paired):
    c, gw, _wx = paired
    code = offer(paired)
    lock = gw.cloud.media_lock
    assert c.portal.call(lock.acquire)
    try:
        assert upload(c, code).status_code == 429
    finally:
        c.portal.call(lock.release)
    assert upload(c, code).status_code == 200
