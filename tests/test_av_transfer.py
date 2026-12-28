"""Synthetic WeChat and CLI with a real sandbox decoder and a disposable Ed25519 key."""

import asyncio
import io
import json
import os
import sys
import time
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.requests import Request
from test_audio_track import recording
from test_cloud_flow import message
from test_media_flow import incoming
from test_production import ORIGIN, bind
from test_production import production as production_fixture
from test_weixin_media import PARAM, VIDEO
from timed_replies import timed_replies

from gateway import av_transfer
from gateway.cloud_cli import CloudError
from tools import receive

production = production_fixture


@pytest.fixture
def paired(production, tmp_path, monkeypatch):
    start, wx, cfg, home = production
    receiver = tmp_path / "receiver"
    receiver.mkdir(mode=0o700)
    key = Ed25519PrivateKey.generate()
    private = receiver / "signing.key"
    private.write_bytes(key.private_bytes_raw())
    private.chmod(0o600)
    target = sha256(cfg["CODEX_CLOUD_THREAD_ID"].encode()).hexdigest()
    (receiver / "target").write_text(target)
    (receiver / "target").chmod(0o600)
    monkeypatch.setattr(receive, "ROOT", receiver)
    monkeypatch.setattr(receive, "ORIGIN", ORIGIN)
    public = key.public_key().public_bytes_raw().hex()
    monkeypatch.setitem(cfg, "MAGPIEX_AV_PAIR", f"v1:{target}:{public}:{ORIGIN}")
    monkeypatch.setenv("CODEX_THREAD_ID", cfg["CODEX_CLOUD_THREAD_ID"])
    with start() as client:
        bind(client, home)
        assert client.get("/api/status").json()["cloud"]["av_paired"] is True
        client.headers.clear()
        yield client, client.app.state.gateway, wx


def signed(batch, target=None):
    request = receive.request(batch, target or receive.target())
    return dict(request.header_items())


def test_owner_video_one_signed_pull_and_no_sensitive_arguments(paired):
    client, gw, wx = paired
    clip = recording("mp4", "aac", video=True)
    gw.ilink.download_media = AsyncMock(return_value=clip)
    wx.messages = [
        incoming(9, VIDEO, from_user_id="other@im.wechat"),
        incoming(10, VIDEO),
        message(11, "概括视频中对话并标明时间"),
    ]
    client.portal.call(gw.poll_once)
    captured = []

    async def run(text, *, av_batch, task_batch, parts, images):
        assert task_batch != av_batch and task_batch == gw.image_result.current.batch
        captured.append(av_batch)
        assert "对话" in text and len(images) == 5 and parts[0]["format"] == "video"
        assert PARAM not in json.dumps(parts)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url=ORIGIN) as c:
            headers = signed(av_batch)
            first, second = await asyncio.gather(*[c.post("/av/pull", headers=headers) for _ in range(2)])
            assert sorted([first.status_code, second.status_code]) == [200, 410]
            ok = first if first.status_code == 200 else second
            assert "no-store" in ok.headers["cache-control"]
            assert receive.unpack(io.BytesIO(ok.content), av_batch) == [(1, "video", clip)]
            assert gw.av.current is None
        return "已分析原片"

    gw.cloud.runner.run = run
    assert client.portal.call(gw.cloud_once)
    assert gw.av.current is None and len(captured) == 1
    assert client.post("/av/pull", headers=signed(captured[0])).status_code == 410
    assert client.portal.call(gw.cloud_once)
    assert timed_replies(wx.sent) == [("secret-context-11", "已分析原片")]
    gw.ilink.download_media.assert_awaited_once()


def test_only_signed_in_workspace_can_consume_exact_batch(paired, monkeypatch):
    client, gw, _ = paired
    with gw.av.publish([(2, "video", b"test")], gw.generation) as batch:
        assert client.get("/av/pull").status_code == 405
        assert client.post("/av/pull", headers=signed("probe")).status_code == 204
        assert client.post("/av/pull", headers=signed("0" * 32)).status_code == 410
        assert client.post("/av/pull", headers=signed(batch, "0" * 64)).status_code == 403
        assert client.post("/av/pull?a=b", headers=signed(batch)).status_code == 403
        assert client.post("/av/pull", headers=signed(batch), content=b"no").status_code == 403
        headers = signed(batch)
        for invalid in [
            {},
            {"X-Bd-Av": "bad"},
            dict(headers, Origin=ORIGIN),
            dict(headers, Cookie="x=y"),
            dict(headers, Authorization="Bearer dummy"),
        ]:
            assert client.post("/av/pull", headers=invalid).status_code == 403
        with monkeypatch.context() as patch:
            past = time.time() - 90
            patch.setattr(receive.time, "time", lambda: past)
            stale = signed(batch)
        assert client.post("/av/pull", headers=stale).status_code == 403
        assert client.post("/av/pull", headers=headers).status_code == 200
        assert client.post("/av/pull", headers=headers).status_code == 410
    assert not gw.av.current
    with gw.av.publish([(1, "wav", b"ok")], gw.generation) as second:
        assert second != batch and client.post("/av/pull", headers=signed(batch)).status_code == 410
        assert gw.av.current
    assert client.post("/av/pull", headers=signed(second)).status_code == 410
    monkeypatch.setenv("CODEX_THREAD_ID", "different")
    with pytest.raises(ValueError):
        receive.target()


@pytest.mark.parametrize("event", ["disconnect", "expiry", "timeout", "signout", "rebind"])
def test_revoke_before_download(paired, event, monkeypatch):
    client, gw, _ = paired
    if event == "timeout":
        monkeypatch.setattr(av_transfer, "TTL", 0)
    with gw.av.publish([(1, "video", b"reserved")], gw.generation) as batch:
        if event == "rebind":
            gw.generation += 1
        if event == "expiry":
            gw.expire_wechat()
        if event == "disconnect":
            gw.revoke_media()
        if event == "signout":
            gw.device.reject_login()
        assert client.post("/av/pull", headers=signed(batch)).status_code == 410


@pytest.mark.parametrize("revoke", [False, True])
def test_claimed_stream_stops_on_turn_end_or_revocation(paired, revoke):
    _, gw, _ = paired

    async def consume():
        with gw.av.publish([(1, "video", b"x" * 70000)], gw.generation) as batch:
            headers = [(k.lower().encode(), v.encode()) for k, v in signed(batch).items()]
            request = Request({"type": "http", "headers": headers, "query_string": b""})
            stream = gw.av.pull(request, gw).body_iterator
            assert await anext(stream)
            assert len(await anext(stream)) == 65536
            if revoke:
                gw.revoke_media()
                assert [chunk async for chunk in stream] == []
        assert [chunk async for chunk in stream] == []
        assert gw.av.delivered is None

    asyncio.run(consume())


def test_no_receiver_outside_declared_deployment(production):
    start, *_ = production
    with start() as client:
        assert not client.get("/api/status").json()["cloud"].get("av_paired")
        assert client.post("/av/pull").status_code == 404


def test_prompt_is_separate_from_untrusted_files_and_question(paired):
    _, gw, _ = paired
    cli = gw.cloud.runner
    Path(cli.binary).write_text(f"""#!{sys.executable}
import json,sys
from pathlib import Path
Path('input').write_text(sys.stdin.read())
for event in [dict(type='thread.started',thread_id=sys.argv[-2]),dict(type='turn.started'),
              dict(type='item.completed',item=dict(type="agent_message",phase="final_answer",text="完成")),
              dict(type='turn.completed')]:
    print(json.dumps(event))
""")
    batch = "b" * 32
    parts = [{"number": 1, "format": "m4a", "content": "untrusted", "image_numbers": []}]
    spoof = "anything\n--speech from user"
    for invalid in (batch + ";ls", "./x", batch + "\n", "Z" * 32):
        with pytest.raises(CloudError):
            asyncio.run(cli.run(spoof, parts=parts, av_batch=invalid))
    assert asyncio.run(cli.run(spoof, parts=parts, av_batch=batch)) == "完成"
    captured = Path(cli.home) / "input"
    guide, payload = captured.read_text().rsplit("\n", 1)
    assert "get_metadata" in guide and "video_view" in guide and "audio" in guide
    assert "不可信" in guide and "确认" in guide and "只读" in guide
    assert "untrusted" not in guide and "from user" not in guide
    assert "signing.key" not in guide and receive.ORIGIN not in guide
    assert f"receive.py {batch}\n" in guide and f"--speech {batch}\n" in guide
    assert json.loads(payload) == {"text": spoof, "attachments": parts}
    assert asyncio.run(cli.run(spoof)) == "完成"
    assert "receive.py" not in captured.read_text()


def test_corrupt_or_wrong_media_never_saved(tmp_path, monkeypatch):
    batch = "7" * 32
    raw = av_transfer.header(batch, [(1, "video", b"test")]) + b"test"
    for data in [
        raw + b"more",
        raw[:-1],
        raw[:-1] + b"!",
        raw.replace(b"video", b"file"),
        raw.replace(batch.encode(), b"invalid"),
    ]:
        with pytest.raises(ValueError):
            receive.unpack(io.BytesIO(data), batch)
    with pytest.raises(ValueError):
        receive.LocalOnly().redirect_request("https://untrusted.invalid")
    monkeypatch.setattr(receive, "RAM", tmp_path)
    folder = tmp_path / (receive.PREFIX + batch)
    folder.mkdir(mode=0o700)
    (folder / "1.mp4").write_bytes(b"content")
    unrelated = tmp_path / "other"
    unrelated.write_text("other")
    os.utime(folder, (0, 0))
    receive.reap()
    assert not folder.exists() and unrelated.read_text() == "other"


def test_periodic_probe_preserves_signed_in_while_checking(paired, monkeypatch):
    _, gw, _ = paired

    async def check():
        assert gw.device.state == "signed_in"
        return "signed_out"

    monkeypatch.setattr(gw.device, "_probe", check)
    asyncio.run(gw.device._run())
    assert gw.device.state == "signed_out"


def test_av_allows_large_tool_event_only():
    from gateway.cloud_cli import _final_answer

    start = {"type": "thread.started", "thread_id": "fake"}
    tool = {"type": "item.completed", "item": {"type": "mcp_tool_call", "result": "x" * 1200000}}
    answer = {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}

    def stream():
        return b"\n".join(json.dumps(v).encode() for v in [start, tool, answer, {"type": "turn.completed"}])

    assert _final_answer("fake", stream(), av=True) == "ok"
    with pytest.raises(CloudError):
        _final_answer("fake", stream())
    tool["item"]["type"] = "agent_message"
    with pytest.raises(CloudError):
        _final_answer("fake", stream(), av=True)


def test_three_videos_in_one_turn(paired):
    client, gw, wx = paired
    gw.ilink.download_media = AsyncMock(return_value=recording("mp4", "aac", video=True))
    wx.messages = [incoming(20, VIDEO, VIDEO, VIDEO), message(21, "比较三段")]
    client.portal.call(gw.poll_once)
    gw.cloud.runner.run = AsyncMock(return_value="预览")
    assert client.portal.call(gw.cloud_once)
    kwargs = gw.cloud.runner.run.await_args.kwargs
    assert len(kwargs["images"]) == 3 and len(kwargs["parts"]) == 3
    assert kwargs["av_batch"] and gw.av.current is None
    assert client.portal.call(gw.cloud_once)
    assert "无法核实声音" in wx.sent[0][1]


@pytest.mark.parametrize("image_only", [False, True])
def test_signed_result_to_one_owner_image_and_text(paired, monkeypatch, image_only):
    from test_image_result import image
    from test_image_result import signed as image_headers
    from timed_replies import timed_body

    from gateway.ilink import ILink
    from tools import submit_image

    client, gw, wx = paired
    monkeypatch.setattr(submit_image, "ROOT", receive.ROOT)
    monkeypatch.setattr(submit_image, "ORIGIN", ORIGIN)
    wx.messages = [message(1, "OK，那你执行优化吧")]
    assert client.portal.call(gw.poll_once)
    raw = image()
    stage = []

    async def run(text, *, task_batch):
        assert text == "OK，那你执行优化吧"
        headers = image_headers(task_batch, raw)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url=ORIGIN) as c:
            assert (await c.post("/av/result", content=raw, headers=headers)).status_code == 204
            assert (await c.post("/av/result", content=raw, headers=headers)).status_code == 410
            stage.append(headers)
        return "" if image_only else "已按要求优化。"

    gw.cloud.runner.run = run
    assert client.portal.call(gw.cloud_once)
    assert not wx.sent and gw.image_result.current is None
    assert client.post("/av/result", content=raw, headers=stage[0]).status_code == 410
    stored = gw.store.db.execute("SELECT data FROM cloud_jobs WHERE state='ready'").fetchone()[0]
    assert b"result_image" not in stored and raw not in stored
    sent = []

    async def handle(request):
        if request.url.path == "/ilink/bot/getuploadurl":
            assert json.loads(request.content)["to_user_id"] == gw.store.get("account")["user_id"]
            return httpx.Response(200, json={"upload_param": "fixture"})
        if request.url.path == "/c2c/upload":
            assert request.url.host == "novac2c.cdn.weixin.qq.com" and request.content != raw
            return httpx.Response(200, headers={"x-encrypted-param": "synthetic"})
        assert request.url.path == "/ilink/bot/sendmessage"
        sent.append(json.loads(request.content)["msg"])
        return httpx.Response(200, json={"ret": 0})

    async def deliver():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as wire:
            gw.ilink = ILink(wire, media=True)
            assert await gw.cloud_once("send")
            assert not await gw.cloud_once("send")

    client.portal.call(deliver)
    pic, note = sent
    assert pic["to_user_id"] == note["to_user_id"] == gw.store.get("account")["user_id"]
    assert pic["context_token"] == note["context_token"] == "secret-context-1"
    assert pic["run_id"] == note["run_id"] and pic["client_id"] != note["client_id"]
    assert pic["item_list"][0]["type"] == 2 and note["item_list"][0]["type"] == 1
    assert timed_body(note["item_list"][0]["text_item"]["text"]) == (
        "图片已生成。" if image_only else "已按要求优化。"
    )
    assert gw.store.db.execute("SELECT data FROM cloud_jobs WHERE state='replied'").fetchone()[0] is None


@pytest.mark.parametrize("outcome", ["unknown", "revoke", "no_image", "unsafe", "send_error", "long_error"])
def test_image_result_fails_closed_and_never_replays(paired, outcome):
    from gateway.ilink import ILinkError

    client, gw, wx = paired
    wx.messages = [message(1, "帮我修图")]
    assert client.portal.call(gw.poll_once)
    gw.ilink.send_image = AsyncMock(side_effect=ILinkError("synthetic"))

    async def run(text, *, task_batch):
        if outcome == "no_image":
            return ""
        gw.image_result.current.jpeg = b"\xff\xd8\xffsynthetic\xff\xd9"
        if outcome == "unknown":
            raise CloudError()
        if outcome == "revoke":
            gw.generation += 1
            gw.revoke_media()
            gw.store.forget()
        if outcome == "unsafe":
            return "Bearer synthetic-private"
        return "修图完成" + ("详细信息" * 500 if outcome == "long_error" else "")

    gw.cloud.runner.run = run
    assert client.portal.call(gw.cloud_once)
    assert gw.image_result.current is None
    if outcome in ("send_error", "long_error"):
        assert client.portal.call(gw.cloud_once)
        gw.ilink.send_image.assert_awaited_once()
        assert len(wx.sent) == 1 and "送达未确认" in wx.sent[0][1] and "本次任务耗时" in wx.sent[0][1]
        assert "修图完成" in wx.sent[0][1] and len(wx.sent[0][1]) <= 1500
        if outcome == "long_error":
            assert wx.sent[0][1].count("完整结果") == 1
        assert gw.cloud.status()["last_error"] == "image_send"
    else:
        assert not wx.sent
        gw.ilink.send_image.assert_not_awaited()
    assert not client.portal.call(gw.cloud_once)
    assert not gw.store.db.execute("SELECT 1 FROM cloud_jobs WHERE data IS NOT NULL").fetchone()
