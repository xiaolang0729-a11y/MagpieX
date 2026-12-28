"""Exercise file results from a paired, synthetic workspace in an owner-only conversation."""

import io
import wave
from unittest.mock import AsyncMock

import httpx
import pytest
from test_cloud_flow import message
from test_direct_tasks import paired as paired_fixture
from test_file_transport import _sample
from test_office_result import BATCH, signed, synthetic_sender
from test_office_result import pair as pair_fixture
from test_production import ORIGIN
from test_production import production as production_fixture

from gateway.result_formats import FILE_MIME, file_limit, file_name
from tools import submit_office as sender

paired = paired_fixture
pair = pair_fixture
production = production_fixture
ROUTE = "/av/office"


def _minute():
    buff = io.BytesIO()
    with wave.open(buff, "wb") as f:
        f.setparams((2, 2, 48000, 0, "NONE", ""))
        f.writeframes(bytes(48000 * 60 * 4))
    return buff.getvalue()


def _file(tmp_path, batch, name, raw):
    folder = tmp_path / ("bd-office-" + batch)
    folder.mkdir(mode=0o700)
    path = folder / name
    path.write_bytes(raw)
    return path


def _key(gw, tmp_path, monkeypatch):
    target, public = synthetic_sender(tmp_path, monkeypatch, gw.cloud.runner.thread_id)
    assert target == gw.cloud.target
    monkeypatch.setattr(gw.office_result, "public", public)
    gw.ilink.send_file = AsyncMock()


@pytest.mark.parametrize("ext", ["mp3", "wav", "mp4", "txt", "png", "pdf"])
def test_owner_result_round_trip(paired, tmp_path, monkeypatch, ext):
    client, gw, wx = paired
    _key(gw, tmp_path, monkeypatch)
    wx.messages = [message(1, "请制作文件")]
    assert client.portal.call(gw.poll_once)
    raw = _minute() if ext == "wav" else _sample(ext)
    name = "测试." + ext

    async def run(text, *, task_batch, **kwargs):
        _file(tmp_path, task_batch, name, raw)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url=ORIGIN) as c:
            assert (await c.post(ROUTE, **signed(task_batch))).status_code == 204
            assert (await c.post(ROUTE, **signed(task_batch))).status_code == 410
        return "网关已接收"

    gw.cloud.runner.run = run
    assert client.portal.call(gw.cloud_once)
    assert client.portal.call(gw.cloud_once)
    gw.ilink.send_file.assert_awaited_once()
    call = gw.ilink.send_file.await_args
    assert call.args[1:5] == (gw.store.get("account")["user_id"], "secret-context-1", name, raw)
    assert not client.portal.call(gw.cloud_once)


def test_no_out_of_turn_send(paired, tmp_path, monkeypatch):
    client, gw, _ = paired
    _key(gw, tmp_path, monkeypatch)
    client.headers.clear()
    _file(tmp_path, BATCH, "作品.mp3", _sample("mp3"))
    assert client.post(ROUTE, **signed()).status_code == 410
    assert client.post(ROUTE, **signed("probe")).status_code == 204
    gw.ilink.send_file.assert_not_awaited()


@pytest.mark.parametrize("ext", sorted(FILE_MIME))
def test_sender_size_and_name_limits_match_gateway(ext):
    name = "样" * 48 + "." + ext
    limit = (20 if FILE_MIME[ext].startswith(("audio/", "video/")) else 8) << 20
    assert sender.file_limit(name) == file_limit(name) == limit
    assert not file_name("x" + name)
    assert not file_name("CON." + ext)
    assert not file_name("bad.exe." + ext)


def test_audio_exact_limit_and_one_byte_over(pair):
    slot, gw, folder, client = pair
    path = folder / "立体声.wav"
    with wave.open(str(path), "wb") as f:
        f.setparams((2, 2, 48000, 0, "NONE", ""))
        f.writeframes(bytes((20 << 20) - 44))
    assert path.stat().st_size == 20 << 20
    with slot.open(gw.generation, BATCH):
        assert client.post(ROUTE, **signed()).status_code == 204
        assert slot.office[0] == path.name and len(slot.office[1]) == 20 << 20
    with path.open("ab") as f:
        f.write(b"\0")
    with pytest.raises(ValueError):
        signed()


@pytest.mark.parametrize("bad", [b"app_secret=test", b"session_key=test", b"untrusted\x00content"])
def test_rejected_content_never_becomes_deliverable(pair, bad):
    slot, gw, folder, client = pair
    (folder / "summary.txt").write_bytes(b" " * 40 + bad)
    with slot.open(gw.generation, BATCH):
        assert client.post(ROUTE, **signed()).status_code == 422
        assert slot.office is None
        assert client.post(ROUTE, **signed()).status_code == 410
