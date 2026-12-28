"""Offline delivery policy for safe CDN selection, bounded retries and operator diagnostics."""

import asyncio
import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from test_weixin_media import CDN, ENCRYPTED, FILE, PARAM, REF, Chunks, packet, poll, request_handler

from gateway import weixin_media as media
from gateway.ilink import ILinkError


def file_with(fields):
    return {**FILE, "file_item": {**FILE["file_item"], "media": fields, "file_name": "私人文档.pdf"}}


@pytest.mark.parametrize("param", [None, "", "conflicting", "invalid value"])
def test_prefer_valid_full_url_even_with_partial_legacy_fields(param):
    url = CDN + "?encrypted_query_param=one+two%2Fthree%3D"
    fields = {**ENCRYPTED, "encrypt_query_param": param, "full_url": url}
    (msg,) = poll(packet(file_with(fields)))
    (ref,) = msg["attachments"]
    assert ref["param"] == "one+two/three="
    assert url not in str(ref) and "conflicting" not in str(ref)


@pytest.mark.parametrize(
    "url", ["https://untrusted.invalid/example", CDN + "?encrypted_query_param=a&duplicate=2"]
)
def test_invalid_full_url_only_uses_independent_valid_field(url):
    (msg,) = poll(packet(file_with({**ENCRYPTED, "full_url": url})))
    assert msg["attachments"][0]["param"] == PARAM
    assert url not in str(msg)


@pytest.mark.parametrize(
    "event",
    [
        httpx.ConnectError("private-server-data"),
        httpx.ReadTimeout("private-server-data"),
        httpx.RemoteProtocolError("private-server-data"),
        *[httpx.Response(status) for status in (408, 429, 500, 502, 503, 504)],
    ],
)
def test_only_get_retries_and_stays_private(event, caplog, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    caplog.set_level(logging.INFO)

    async def action(api):
        return await api.download_media(REF, 8)

    data, requests = request_handler(action, event, httpx.Response(200, content=b"sample"))
    assert data == b"sample"
    assert len(requests) == 2 and requests[0] is not requests[1]
    for req in requests:
        assert req.method == "GET" and str(req.url.copy_with(query=None)) == CDN
        assert dict(req.url.params) == {"encrypted_query_param": PARAM}
        assert not {"authorization", "cookie", "x-wechat-uin"}.intersection(req.headers)
    sleep.assert_awaited_once()
    assert "stage=download" in caplog.text and "retry" in caplog.text
    assert all(s not in caplog.text for s in ("private-server-data", "ticket", CDN))


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.RemoteProtocolError, None])
def test_transient_failure_exhausts_limit_with_no_data_leak(error, caplog, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    caplog.set_level(logging.INFO)

    async def action(api):
        with pytest.raises(ILinkError, match="^Media unavailable$"):
            await api.download_media(REF, 16)

    def failure():
        return error("private-server-data") if error else httpx.Response(503, text="private-server-data")

    _, requests = request_handler(action, *(failure() for _ in range(3)))
    assert len(requests) == 3
    assert sleep.await_count == 2
    reason = {httpx.ReadTimeout: "timeout", httpx.RemoteProtocolError: "network", None: "http_503"}[error]
    assert f"reason={reason} attempt=3 action=stop" in caplog.text
    assert "private-server-data" not in caplog.text and "ticket" not in caplog.text


@pytest.mark.parametrize("status", [401, 403, 404, 410, 429, 503])
def test_permanent_or_excessive_retry_after_does_not_repeat(status, monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(REF, 16)

    stream = Chunks([b"unread"])
    request_handler(action, httpx.Response(status, headers={"Retry-After": "120"}, stream=stream))
    assert stream.closed and not stream.read
    sleep.assert_not_awaited()


def test_backoff_respects_small_retry_after_and_closes_rejected_stream(monkeypatch):
    stream = Chunks([b"unread"])
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    async def action(api):
        return await api.download_media(REF, 16)

    data, _ = request_handler(
        action,
        httpx.Response(429, headers={"Retry-After": "1"}, stream=stream),
        httpx.Response(200, content=b"ok"),
    )
    assert stream.closed and not stream.read and data == b"ok"
    sleep.assert_awaited_once_with(1)


def test_metadata_and_stream_faults_only_report_safe_categories(caplog):
    caplog.set_level(logging.DEBUG)
    fields = {**ENCRYPTED, "aes_key": "bad-private-key"}
    (msg,) = poll(packet(file_with(fields)))
    assert "media_error" in msg

    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(REF, 4)

    request_handler(action, httpx.Response(200, stream=Chunks([b"private-server-data"])))
    assert "stage=metadata" in caplog.text and "reason=key" in caplog.text
    assert "stage=download" in caplog.text and "reason=oversize" in caplog.text
    for secret in ("私人文档", CDN, "ticket", "bad-private-key", "private-server-data"):
        assert secret not in caplog.text + str(msg)


def test_backoff_is_inside_deadline_and_cancellable(monkeypatch):
    monkeypatch.setattr(media, "_TIMEOUT", 0.02)

    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(REF, 8)

    request_handler(action, httpx.Response(503))


def test_shutdown_during_backoff_stops_without_further_requests(monkeypatch):
    async def action(api):
        entered = asyncio.Event()

        async def pause(_):
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio, "sleep", pause)
        task = asyncio.create_task(api.download_media(REF, 8))
        await asyncio.wait_for(entered.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    request_handler(action, httpx.Response(503))


def test_interrupted_body_is_closed_and_discarded_before_retry(monkeypatch, caplog):
    class Interrupted(Chunks):
        async def __aiter__(self):
            yield b"partial"
            raise httpx.ReadError("private-server-data")

    stream = Interrupted([])

    async def pause(_):
        assert stream.closed

    async def action(api):
        return await api.download_media(REF, 8)

    monkeypatch.setattr(asyncio, "sleep", pause)
    result, _ = request_handler(
        action, httpx.Response(200, stream=stream), httpx.Response(200, content=b"complete")
    )
    assert result == b"complete"
    assert "private-server-data" not in caplog.text


def test_document_download_uses_document_limits_through_ilink_and_worker():
    raw = b"doc" * (4 << 20)
    (msg,) = poll(
        packet({**FILE, "file_item": {**FILE["file_item"], "file_name": "公告 .PDF", "len": len(raw)}})
    )
    from test_weixin_media import encrypted

    async def action(api):
        return await api.download_media(msg["attachments"][0])

    data, _ = request_handler(action, httpx.Response(200, content=encrypted(raw)))
    assert data == raw


def test_file_size_classification_respects_type():
    for suffix, size, allowed in [
        (".PDF", 100 << 20, True),
        (".txt", (100 << 20) + 1, False),
        (".MP4", 11 << 20, False),
        (".png", 11 << 20, False),
    ]:
        fields = {**FILE["file_item"], "file_name": "原件" + suffix, "len": str(size)}
        (msg,) = poll(packet({"type": 4, "file_item": fields}))
        assert ("attachments" in msg) is allowed
        if not allowed:
            assert ("100 MiB" if suffix == ".txt" else "10 MiB") in msg["media_error"]


def test_metadata_recovery_never_logs_or_copies_original_fields(caplog):
    fields = {
        "file_name": "private-doc.pdf",
        "len": 123,
        "md5": "private-digest",
        "hidden-private-field": "private-value",
    }
    (msg,) = poll(packet({"type": 4, "file_item": fields}))
    assert msg["document_retry"] is True and "attachments" not in msg
    assert "kind=file" in caplog.text and "has_length=1" in caplog.text
    assert all(
        s not in str(msg) + caplog.text
        for s in ("private-doc", "private-digest", "hidden-private-field", "private-value")
    )


def test_single_owner_question_can_quote_exactly_one_downloadable_file():
    quote = {
        "type": 1,
        "text_item": {"text": "分析此文件"},
        "ref_msg": {"title": "ignored", "message_item": FILE},
    }
    (msg,) = poll(packet(quote))
    assert msg["text"] == "分析此文件" and msg["attachments"][0]["name"] == "报价清单.xlsx"
    assert msg["quoted_file"] and "ignored" not in str(msg)
    assert not poll(packet(quote, FILE), packet(quote, group_id="other"), packet(quote), media=False)
    assert not poll(packet(quote, FILE), packet(quote, group_id="other"))
    for ref in [
        dict(FILE, ref_msg={}),
        dict(FILE, is_completed=False),
        dict(FILE, text_item={"text": "ignore"}),
    ]:
        assert not poll(packet({**quote, "ref_msg": {"message_item": ref}}))
