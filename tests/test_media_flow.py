"""All credentials, CDN responses, login, Weixin delivery and CLI calls here are synthetic."""

import asyncio
import io
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from test_cloud_flow import message
from test_production import authenticate, bind
from test_production import production as production_fixture
from test_weixin_media import ENCRYPTED, IMAGE, KEY, PARAM, SPOKEN, VOICE, encrypted
from timed_replies import timed_replies, timed_reply

from gateway import store
from gateway.cloud_cli import CloudError
from gateway.ilink import ILinkError
from gateway.policy import CONFIRMATION

production = production_fixture

FILE = {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "不可泄露密钥.docx"}}
CSV = {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "隐私文件名.csv"}}
TEXT = {"type": 1, "text_item": {"text": "概括要点"}}


def incoming(mid, *items, **extra):
    return message(mid, "", item_list=items, **extra)


def picture():
    output = io.BytesIO()
    Image.new("RGB", (80, 80), "green").save(output, format="PNG")
    return output.getvalue()


def deliver(c, gw):
    while c.portal.call(gw.cloud_once):
        pass


def test_restart_and_protected_media_into_one_pinned_cloud_turn(production):
    start, wx, cfg, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [
            incoming(1, IMAGE, from_user_id="fake@im.wechat"),
            incoming(2, IMAGE, group_id="outside"),
            incoming(3, IMAGE, ref_msg={"text": "other"}),
            incoming(4, IMAGE),
            incoming(4, IMAGE),
            incoming(5, CSV),
        ]
        assert c.portal.call(gw.poll_once)
        status = c.get("/api/status")
        assert status.json()["cloud"]["media"]["count"] == 2
        assert "隐私文件名" not in status.text and PARAM not in status.text
        deliver(c, gw)
        assert len(wx.sent) == 1 and "2 个附件的信息" in wx.sent[0][1]
        assert "提问后才下载" in wx.sent[0][1] and "用文字提问" in wx.sent[0][1]
    raw = (home.parent / "gateway" / "gateway.db").read_bytes()
    assert all(secret.encode() not in raw for secret in [PARAM, KEY.hex(), "隐私文件名"])
    wx.messages = [incoming(5, CSV), message(6, "请对比图表"), message(6, "第二次")]
    with start() as c:
        authenticate(c, home)
        gw = c.app.state.gateway
        assert c.portal.call(gw.poll_once)
        assert gw.cloud.status()["media"]["count"] == 0
        assert gw.cloud.status()["counts"] == {"replied": 1, "queued": 1}
    with start() as c:
        authenticate(c, home)
        gw = c.app.state.gateway
        executable = Path(cfg["CODEX_CLOUD_BIN"])
        executable.write_text(f"""#!{sys.executable}
import os,sys,json
from pathlib import Path
assert sys.argv[1:6]==["exec","--cloud","--json","--skip-git-repo-check","resume"]
assert sys.argv[6]=="--image" and sys.argv[-2:]==[{cfg["CODEX_CLOUD_THREAD_ID"]!r},"-"]
path=Path(sys.argv[7])
assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
assert path.read_bytes()[:2]==bytes.fromhex("ffd8")
prompt=sys.stdin.read()
assert "不可信" in prompt and "只读" in prompt
Path("captured").write_text(prompt)
Path("image-path").write_text(str(path))
print(json.dumps(dict(type="thread.started",thread_id=sys.argv[-2])))
print(json.dumps(dict(type="turn.started")))
print(json.dumps(dict(type="item.completed",item=dict(type="agent_message",phase="final_answer",text="两份已对比"))))
print(json.dumps(dict(type="turn.completed")))
""")
        calls = []

        def cdn(req):
            assert req.url.host == "novac2c.cdn.weixin.qq.com"
            assert "authorization" not in req.headers
            calls.append(req)
            return httpx.Response(
                200, content=picture() if len(calls) == 1 else encrypted("商品,价格\n橙子,18".encode())
            )

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(cdn)) as client:
                original = gw.ilink.client
                gw.ilink.client = client
                try:
                    assert await gw.cloud_once()
                finally:
                    gw.ilink.client = original

        c.portal.call(run)
        assert len(calls) == 2
        assert gw.cloud.status()["counts"] == {"replied": 1, "ready": 1}
        assert not Path((home / "image-path").read_text()).exists()
        prompt = (home / "captured").read_text()
        assert all(
            value not in prompt
            for value in [PARAM, KEY.hex(), "隐私文件名", "secret-context", cfg["ADMIN_KEY"]]
        )
        query = json.loads(prompt.splitlines()[-1])
        assert query["text"] == "请对比图表"
        assert query["attachments"][0]["image_numbers"] == [1]
        assert "橙子" in query["attachments"][1]["content"]
        deliver(c, gw)
        assert timed_reply(wx.sent[-1]) == ("secret-context-6", "两份已对比")
        assert gw.store.get("pending_media") is None
        assert not c.portal.call(gw.cloud_once)


@pytest.mark.parametrize("action", ["取消附件", "/cancel", "删除文档", "同意", "password: test"])
def test_cancel_and_block_before_media_download(action, production):
    start, wx, _, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        gw.ilink.download_media = AsyncMock()
        wx.messages = [incoming(1, IMAGE), message(2, action)]
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        assert len(wx.sent) == 1
        assert not (home / "calls").exists() and gw.store.get("pending_media") is None
        gw.ilink.download_media.assert_not_awaited()
        if action in ["删除文档", "同意"]:
            assert wx.sent[-1][1] == CONFIRMATION


def test_review_never_downloads_before_acceptance_or_shows_raw_name(production):
    start, wx, _, home = production
    with start(CODEX_CLOUD_MODE="review") as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [incoming(1, CSV, TEXT)]
        c.portal.call(gw.poll_once)
        status = c.get("/api/status")
        job = status.json()["cloud"]["pending"][0]
        assert "CSV" in job["text"] and "隐私文件名" not in status.text and PARAM not in status.text
        assert not c.portal.call(gw.cloud_once)
        gw.cloud.decide(job["id"], False)
        assert not c.portal.call(gw.cloud_once) and not wx.sent


def test_pending_expiry_and_unrelated_text_stays_plain(production, monkeypatch):
    start, wx, _, home = production
    clock = [store.now()]
    monkeypatch.setattr(store, "now", lambda: clock[0])
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [incoming(1, FILE)]
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        clock[0] += 301
        assert gw.cloud.status()["media"]["count"] == 0
        gw.store.cleanup()
        assert gw.store.get("pending_media") is None
        wx.messages = [message(2, "另一件事")]
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        assert timed_reply(wx.sent[-1]) == ("secret-context-2", "模拟最终答复")


def test_invalid_batches_never_submit_partial_queries(production):
    start, wx, _, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [
            incoming(1, CSV, IMAGE, IMAGE, FILE, TEXT),
            incoming(2, VOICE),
            incoming(3, {"type": 4, "file_item": {"file_name": "file.exe", "media": ENCRYPTED}}, TEXT),
            incoming(4, CSV, TEXT),
            incoming(5, IMAGE, TEXT),
            incoming(6, IMAGE, TEXT),
            incoming(7, IMAGE, CSV, TEXT),
        ]
        gw.ilink.download_media = AsyncMock(
            side_effect=[
                b"password: do-not-print",
                b"not an image",
                ILinkError("private ticket"),
                picture(),
                ILinkError(),
            ]
        )
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        assert len(wx.sent) == 7 and not (home / "calls").exists()
        for (_, reply), fragment in zip(
            wx.sent, ["最多", "转写", "不支持", "凭据", "无法读取", "下载失败", "下载失败"], strict=True
        ):
            assert fragment in reply and "do-not-print" not in reply and "private ticket" not in reply
            if fragment == "下载失败":
                assert "下载原件" in reply and "「文件」App" in reply
                assert all(text in reply for text in ("10 MiB", "20 MiB", "100 MiB", "「文件」发送"))
                assert "补传文件" not in reply
                assert "已过期" not in reply and "已重试" not in reply


def test_disconnect_during_fetch_purges_submission(production):
    start, wx, _, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [incoming(1, IMAGE, TEXT)]
        c.portal.call(gw.poll_once)

        async def fetch(*args):
            gw.generation += 1
            gw.store.forget()
            return picture()

        gw.ilink.download_media = fetch
        deliver(c, gw)
        assert not wx.sent and not (home / "calls").exists() and not gw.store.stats()["bound"]


def test_spoken_text_with_and_without_caption(production):
    start, wx, _, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        gw.cloud.runner.run = AsyncMock(return_value="模拟回执")
        gw.ilink.download_media = AsyncMock(return_value=picture())
        wx.messages = [incoming(1, SPOKEN), incoming(2, IMAGE, SPOKEN)]
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        calls = gw.cloud.runner.run.await_args_list
        assert calls[0].args == calls[1].args == ("语音识别结果",)
        assert not calls[0].kwargs and len(calls[1].kwargs["images"]) == 1
        assert timed_replies(wx.sent) == [
            ("secret-context-1", "模拟回执"),
            ("secret-context-2", "模拟回执"),
        ]


def test_abnormal_cloud_turn_also_removes_temp_files(production):
    start, _, cfg, home = production
    with start() as c:
        runner = c.app.state.gateway.cloud.runner
        Path(cfg["CODEX_CLOUD_BIN"]).write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
Path("temp-path").write_text(sys.argv[7])
sys.exit(1)
""")
        with pytest.raises(CloudError):
            asyncio.run(runner.run("读取图片", parts=[{"content": "one"}], images=[b"test"]))
        assert not Path((home / "temp-path").read_text()).parent.exists()


@pytest.mark.parametrize(
    "secret",
    ["密码,示例文本", "access_token,abc", "API Key,not-a-real-key", "A1=密码\tB1=值", "密钥\n示例"],
)
def test_secret_columns_never_forwarded(production, secret):
    start, wx, _, home = production
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [incoming(1, CSV, TEXT)]
        gw.ilink.download_media = AsyncMock(return_value=secret.encode())
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        assert not (home / "calls").exists() and "凭据" in wx.sent[-1][1]


def test_busy_preview_is_reused_once_then_released(production, monkeypatch):
    from gateway import cloud_queue

    start, wx, _, home = production
    clock = [store.now()]
    monkeypatch.setattr(store, "now", lambda: clock[0])
    elapsed_ms = [0]
    monkeypatch.setattr(cloud_queue, "_now_ms", lambda: clock[0] * 1000 + elapsed_ms[0])

    async def download(*args, **kwargs):
        elapsed_ms[0] += 820
        return picture()

    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [incoming(1, IMAGE), message(2, "看看图里的产品")]
        gw.ilink.download_media = AsyncMock(side_effect=download)
        gw.cloud.runner.run = AsyncMock(side_effect=[CloudError("busy"), "已看到图片"])
        c.portal.call(gw.poll_once)
        deliver(c, gw)
        assert not wx.sent and gw._busy_preview
        clock[0] += 3
        deliver(c, gw)
        assert gw._busy_preview is None
        assert wx.sent == [("secret-context-2", "已看到图片\n\n⏱ 本次任务耗时 3.8 秒")]
        gw.ilink.download_media.assert_awaited_once()


def test_receipt_cannot_outlast_attachment_window(production, monkeypatch):
    start, wx, _, home = production
    clock = [store.now()]
    monkeypatch.setattr(store, "now", lambda: clock[0])
    with start() as c:
        bind(c, home)
        gw = c.app.state.gateway
        wx.messages = [incoming(1, IMAGE)]
        c.portal.call(gw.poll_once)
        clock[0] += 301
        deliver(c, gw)
        assert not wx.sent
        gw.store.cleanup()
        c.portal.call(gw.poll_once)
        assert not gw.store.get("pending_media")
