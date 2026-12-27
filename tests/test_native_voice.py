"""Synthetic native voice, sealed owner handoff and a real isolated SILK decoder."""

import asyncio
import json
import math
import os
import struct
import wave
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pysilk
import pytest
from test_audio_track import recording
from test_av_transfer import paired as paired_fixture
from test_av_transfer import signed
from test_cloud_cli import OK, events
from test_cloud_cli import runner as runner_fixture
from test_ilink import ACCOUNT
from test_media_flow import incoming, picture
from test_production import ORIGIN
from test_production import production as production_fixture
from test_weixin_media import (
    ENCRYPTED,
    IMAGE,
    KEY,
    PARAM,
    SPOKEN,
    VOICE,
    encrypted,
    packet,
    request_handler,
)
from timed_replies import timed_replies

from gateway import attachments
from gateway import media_pipeline as pipeline
from gateway import weixin_media as wire
from gateway.cloud_cli import CloudError
from gateway.native_voice import MAX_PCM, RATE
from tools import av_normalize, receive

paired = paired_fixture
production = production_fixture
runner = runner_fixture


def pcm():
    return b"".join(struct.pack("<h", int(12000 * math.sin(n * 0.2))) for n in range(24000))


def silk(tencent=True):
    output = BytesIO()
    pysilk.encode(BytesIO(pcm()), output, 24000, 24000, tencent=tencent)
    return output.getvalue()


def raw(**params):
    return {"type": 3, "voice_item": {"media": ENCRYPTED, **params}}


def parse(*items):
    return wire.parse_media(list(items), native_voice=True)


def check_audio(data):
    assert data.startswith(b"RIFF") and b"private-note" not in data
    with wave.open(BytesIO(data)) as wav:
        assert wav.getframerate() == RATE and wav.getnchannels() == 1 and wav.getsampwidth() == 2
        assert abs(wav.getnframes() - RATE) < RATE // 10


def convert(content, voice=VOICE):
    refs = parse(voice)["attachments"]
    link = SimpleNamespace(download_media=AsyncMock(return_value=content))
    originals = []
    (part,), pictures = asyncio.run(pipeline.prepare(link, refs, originals=originals))
    assert part["format"] == "wav" and part["native_voice"] is True and part["number"] == 1
    assert not part["image_numbers"] and not pictures
    assert "尚未听写" in part["content"] and "private-note" not in part["content"]
    [(num, kind, data)] = originals
    assert (num, kind) == (1, "wav")
    return data


def test_single_voice_only_uses_protected_direct_path_and_preserves_transcript():
    assert wire.parse_media([VOICE])["text"] == ""
    assert parse(SPOKEN) == {"text": "语音识别结果", "voice_transcript": True}
    assert parse(raw(text="  "), IMAGE)["media_error"]
    assert parse(VOICE, VOICE)["media_error"]
    assert parse(IMAGE, VOICE)["media_error"]
    assert parse(VOICE, {"type": 1, "text_item": {"text": "other"}})["media_error"]
    for voice in (VOICE, raw(text=" "), raw(encode_type=6, playtime="60000"), raw(encode_type="6")):
        result = parse(voice)
        assert result["text"] == wire.VOICE_QUERY and result["native_voice"] is True
        assert len(result["attachments"]) == 1 and result["attachments"][0]["native_voice"] is True


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": False},
        {"media": ENCRYPTED, "playtime": 60001},
        {"media": ENCRYPTED, "playtime": -1},
        {"media": ENCRYPTED, "encode_type": {}},
        {"media": ENCRYPTED, "encode_type": 1, "sample_rate": "bad"},
        {"media": {"encrypt_query_param": PARAM}},
        {"media": {"full_url": "https://outside.invalid/", "aes_key": "bad"}},
    ],
)
def test_bad_voice_reference_does_not_release_private_data(body):
    result = parse({"type": 3, "voice_item": body})
    assert not result["text"] and result["media_error"] and "attachments" not in result
    assert PARAM not in str(result) and KEY.hex() not in str(result)


@pytest.mark.parametrize("tencent", [True, False])
def test_wire_to_silk_to_pcm_wav_with_real_decryption(tencent):
    payload = silk(tencent)
    if not tencent:
        payload += b"\xff\xff"

    async def scenario(link):
        link.native_voice = True
        _, messages = await link.poll(ACCOUNT, "")
        [msg] = messages
        assert msg["text"] == wire.VOICE_QUERY and msg["native_voice"]
        originals = []
        parts, pictures = await pipeline.prepare(link, msg["attachments"], originals=originals)
        assert not pictures and PARAM not in json.dumps(parts) and KEY.hex() not in json.dumps(parts)
        [(number, kind, content)] = originals
        assert (number, kind) == (1, "wav")
        return content

    untrusted = [
        packet(VOICE, from_user_id="outsider@im.wechat"),
        packet(VOICE, group_id="room"),
        packet(VOICE, ref_msg={"text": "untrusted"}),
    ]
    data, (_, request) = request_handler(
        scenario,
        {"msgs": [*untrusted, packet(raw(encode_type=6, text="", playtime=1000))]},
        httpx.Response(200, content=encrypted(payload)),
    )
    assert request.url.host == "novac2c.cdn.weixin.qq.com" and "authorization" not in request.headers
    check_audio(data)
    assert len(data) == 32044 and any(data[44:])


@pytest.mark.parametrize("fmt,codec", [("wav", "pcm_s16le"), ("mp3", "libmp3lame"), ("ogg", "libopus")])
def test_container_audio_and_removed_metadata(fmt, codec):
    check_audio(convert(recording(fmt, codec, layout="stereo")))


def test_amr_and_amr_wideband():
    # Fifty synthetic 20 ms packets in each AMR variant.
    check_audio(convert(b"#!AMR\n" + (b"\x3c" + bytes(31)) * 50, raw(encode_type=5)))
    check_audio(convert(b"#!AMR-WB\n" + (b"\x04" + bytes(17)) * 50, raw(encode_type=5)))


def test_raw_pcm_requires_declared_rate_and_sample_size():
    data = pcm()
    check_audio(convert(data, raw(encode_type=1, sample_rate=24000, bits_per_sample=16)))
    for voice in (
        VOICE,
        raw(encode_type=1, sample_rate=24000),
        raw(encode_type=6, sample_rate=24000, bits_per_sample=16),
    ):
        with pytest.raises(pipeline.MediaError, match="语音"):
            convert(data, voice)


@pytest.mark.parametrize(
    "payload",
    [
        b"#!SILK_V3",
        b"#!SILK_V3\xff",
        b"#!SILK_V3\xff\xffsecret",
        b"#!SILK_V3\x00\x00",
        b"#!SILK_V3\x00\x10secret",
        b"#!SILK_V3\x01\x00",
        b"https://example.invalid/secret",
        b"file:secret",
        b"RIFF\x00\x00\x00\x00WAVEsecret",
        b"\x02#!SILK_V3\xf0\x00secret",
    ],
)
def test_malformed_data_fails_closed_with_fixed_explanation(payload):
    with pytest.raises(pipeline.MediaError) as caught:
        convert(payload)
    assert str(caught.value) == pipeline.BAD_VOICE


def test_actual_silk_frames_limit_despite_short_declared_duration():
    clip = silk()
    minute = clip[:10] + clip[10:] * 60
    assert len(convert(minute)) == MAX_PCM + 44
    with pytest.raises(pipeline.MediaError, match="语音"):
        convert(minute + clip[10:], raw(encode_type=6, playtime=5))
    with pytest.raises(pipeline.MediaError, match="语音"):
        convert(recording("wav", "pcm_s16le", seconds=61))
    with pytest.raises(pipeline.MediaError, match="语音"):
        convert(recording("wav", "pcm_s16le")[:-1024])


def test_no_unpaired_or_nonfinal_voice_download():
    refs = parse(VOICE)["attachments"]
    link = SimpleNamespace(download_media=AsyncMock())
    for group, originals in ((refs, None), (refs * 2, []), ([{"kind": "voice"}], [])):
        with pytest.raises(pipeline.MediaError):
            asyncio.run(pipeline.prepare(link, group, originals=originals))
    link.download_media.assert_not_called()


def test_expanded_wav_included_in_signed_batch_size(monkeypatch):
    refs = [{"kind": "file", "name": "a.wav"}, *parse(VOICE)["attachments"]]
    source = recording("wav", "pcm_s16le")
    link = SimpleNamespace(download_media=AsyncMock(side_effect=[source, silk()]))
    monkeypatch.setattr(attachments, "MAX_BATCH_BYTES", len(source) + 10000)
    originals = []
    with pytest.raises(pipeline.MediaError, match="拆分"):
        asyncio.run(pipeline.prepare(link, refs, originals=originals))
    assert not originals


def test_voice_question_joins_preceding_image_only_once_and_is_signed(paired):
    client, gw, wx = paired
    assert gw.ilink.native_voice
    gw.ilink.download_media = AsyncMock(side_effect=[picture(), silk()])
    wx.messages = [incoming(1, IMAGE), incoming(2, VOICE), incoming(2, VOICE)]
    assert client.portal.call(gw.poll_once)
    assert gw.store.get("pending_media") is None
    runs = []

    async def run(text, *, av_batch, parts, images, **kwargs):
        runs.append(text)
        assert text == wire.VOICE_QUERY and [p["format"] for p in parts] == ["image", "wav"]
        assert len(images) == 1 and "native_voice" not in parts[0] and parts[-1]["native_voice"] is True
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url=ORIGIN) as c:
            headers = signed(av_batch)
            response = await c.post("/av/pull", headers=headers)
            assert response.status_code == 200
            [(number, kind, data)] = receive.unpack(BytesIO(response.content), av_batch)
            assert (number, kind) == (2, "wav")
            check_audio(data)
            assert (await c.post("/av/pull", headers=headers)).status_code == 410
        return "已处理语音提问"

    gw.cloud.runner.run = run
    assert client.portal.call(gw.cloud_once) and client.portal.call(gw.cloud_once)
    assert not client.portal.call(gw.cloud_once) and len(runs) == 1
    assert timed_replies(wx.sent) == [("secret-context-2", "已处理语音提问")]


def test_receipt_offers_voice_only_while_one_attachment_slot_remains(paired):
    client, gw, wx = paired
    for n in range(1, 4):
        wx.messages = [incoming(n, IMAGE)]
        assert client.portal.call(gw.poll_once) and client.portal.call(gw.cloud_once)
        receipt = wx.sent[-1][1]
        assert f"已收到 {n} 个附件的信息" in receipt and "最多 3 个" in receipt
        assert "提问后才下载" in receipt and "5 分钟内" in receipt and "取消附件" in receipt
        assert ("语音" in receipt) is (n < 3)
        assert ("60 秒内" in receipt) is (n < 3)


def test_native_voice_without_signed_pull_never_returns_a_guessed_answer(paired):
    client, gw, wx = paired
    gw.ilink.download_media = AsyncMock(return_value=silk())
    gw.cloud.runner.run = AsyncMock(return_value="猜测的结果")
    wx.messages = [incoming(1, VOICE)]
    assert client.portal.call(gw.poll_once)
    assert client.portal.call(gw.cloud_once) and client.portal.call(gw.cloud_once)
    gw.cloud.runner.run.assert_awaited_once()
    assert "语音" in wx.sent[-1][1] and "猜测" not in wx.sent[-1][1]


def test_prompt_only_accepts_a_verified_final_voice_with_both_channels(runner):
    cli = runner("Path('prompt').write_bytes(sys.stdin.buffer.read())\n" + events(OK))
    captured = Path(cli.home) / "prompt"
    task, av = "a" * 32, "b" * 32
    audio = {"number": 1, "format": "wav", "content": "native_voice", "image_numbers": []}
    spoken = {**audio, "native_voice": True}
    for text, parts, batch, transfer in [
        ("别的问题", [spoken], task, av),
        (wire.VOICE_QUERY, [spoken], None, av),
        (wire.VOICE_QUERY, [spoken], task, None),
        (wire.VOICE_QUERY, [{**spoken, "format": "mp3"}], task, av),
        (wire.VOICE_QUERY, [spoken, audio], task, av),
        (wire.VOICE_QUERY, [spoken, spoken], task, av),
    ]:
        with pytest.raises(CloudError):
            asyncio.run(cli.run(text, parts=parts, task_batch=batch, av_batch=transfer))
        assert not captured.exists()
    for part in (spoken, audio):
        asyncio.run(cli.run(wire.VOICE_QUERY, parts=[part], task_batch=task, av_batch=av))
        guide, body = captured.read_text().rsplit("\n", 1)
        assert ("native_voice" in guide) is (part is spoken)
        assert f"--speech {av}" in guide
        assert json.loads(body) == {"text": wire.VOICE_QUERY, "attachments": [part]}


@pytest.mark.skipif(
    not hasattr(os, "memfd_create")
    or not all(os.path.isfile("/usr/bin/" + name) for name in ("ffmpeg", "ffprobe", "prlimit")),
    reason="Requires the local Linux receiver tools",
)
def test_silk_normalizes_to_existing_offline_speech_input():
    signed_audio = convert(silk())
    raw_pcm = av_normalize.pcm(av_normalize.normalize(signed_audio, "wav"))
    assert any(raw_pcm) and abs(len(raw_pcm) - RATE * 2) < RATE // 4
