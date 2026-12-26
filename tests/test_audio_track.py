"""Only synthetic, in-memory media. No audio fixtures or user metadata on disk."""

import asyncio
import sys
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import av
import pytest
from test_visuals import clip

from gateway.media_pipeline import MediaError, prepare
from gateway.visuals import _tracks, extract_visual


def recording(fmt, codec, *, seconds=1, rate=16000, layout="mono", video=False):
    buf = BytesIO()
    with av.open(buf, mode="w", format=fmt) as out:
        out.metadata["comment"] = "private-note"
        audio = out.add_stream(codec, rate=rate)
        audio.cctx.layout = layout
        if video:
            stream = out.add_stream("libx264", rate=10)
            stream.cctx.width, stream.cctx.height = 128, 64
            stream.cctx.pix_fmt = "yuv420p"
            stream.cctx.thread_count = 1
            stream.cctx.options = {"preset": "ultrafast"}
            for n in range(10):
                frame = av.VideoFrame(128, 64, "yuv420p")
                for plane in frame.planes:
                    plane.update(bytes(plane.buffer_size))
                frame.pts = n
                for packet in stream.encode(frame):
                    out.mux(packet)
            for packet in stream.encode():
                out.mux(packet)
        for start in range(0, rate * seconds, 1024):
            frame = av.AudioFrame("s16", layout, min(1024, rate * seconds - start))
            frame.sample_rate = rate
            frame.pts = start
            frame.planes[0].update(bytes(frame.planes[0].buffer_size))
            for packet in audio.encode(frame):
                out.mux(packet)
        for packet in audio.encode():
            out.mux(packet)
    return buf.getvalue()


def test_video_preview_identifies_track_without_claiming_silence_or_speech():
    note, frames = extract_visual(recording("mp4", "aac", video=True), "video")
    assert len(frames) == 5
    assert "检测到 1 条音轨（约 1.00 秒）" in note
    assert "是否有声" in note and "预览未读取音轨" in note
    assert "private-note" not in note
    silent, _ = extract_visual(clip(), "video")
    assert "未检测到音轨" in silent and "预览未读取音轨" in silent


def test_unknown_track_duration_and_mismatched_tracks():
    track = SimpleNamespace(duration=None, time_base=None)
    container = SimpleNamespace(streams=SimpleNamespace(audio=[track]))
    assert "时长未知" in _tracks(container)
    with pytest.raises(ValueError, match="视频"):
        extract_visual(recording("mp4", "aac", video=True, seconds=61), "video")


@pytest.mark.parametrize(
    "kind,fmt,codec,demuxer",
    [
        (".mp3", "mp3", "libmp3lame", "mp3"),
        (".m4a", "ipod", "aac", "mov"),
        (".wav", "wav", "pcm_s16le", "wav"),
    ],
)
def test_validate_decodable_audio_in_memory(monkeypatch, kind, fmt, codec, demuxer):
    payload = recording(fmt, codec, layout="stereo")
    spy = Mock(wraps=av.open)
    monkeypatch.setattr(av, "open", spy)
    note, frames = extract_visual(payload, kind)
    assert not frames and "音频约 1." in note and "2 声道" in note
    assert "private-note" not in note
    args, kwargs = spy.call_args
    assert isinstance(args[0], BytesIO)
    assert kwargs["format"] == demuxer
    options = kwargs["container_options"]
    assert options["protocol_whitelist"] == "none" and options["codec_whitelist"]
    if demuxer == "mov":
        assert options["enable_drefs"] == options["use_absolute_path"] == "0"
    with pytest.raises(ValueError):
        kwargs["io_open"]("file:private-note", 0, {})


@pytest.mark.parametrize("kind", (".mp3", ".wav", ".m4a"))
def test_no_probing_links_and_playlists(monkeypatch, kind):
    spy = Mock(wraps=av.open)
    monkeypatch.setattr(av, "open", spy)
    for invalid in (b"#EXTM3U\nfile:private-note", b"https://example.invalid/private-note"):
        with pytest.raises(ValueError, match="音频") as err:
            extract_visual(invalid, kind)
        assert "private-note" not in str(err.value)
    spy.assert_not_called()


def test_reject_video_as_m4a_wrong_format_long_corrupt_and_out_of_range_audio():
    wav = recording("wav", "pcm_s16le")
    for payload, kind in [
        (recording("mp4", "aac", video=True), ".m4a"),
        (wav, ".mp3"),
        (wav[:32], ".wav"),
        (wav[:-200], ".wav"),
        (recording("wav", "pcm_s16le", seconds=61), ".wav"),
        (recording("wav", "pcm_s16le", layout="5.1"), ".wav"),
        (recording("wav", "pcm_s16le", rate=192000), ".wav"),
        (recording("wav", "pcm_alaw"), ".wav"),
    ]:
        with pytest.raises(ValueError, match="音频"):
            extract_visual(payload, kind)
    note, images = extract_visual(recording("wav", "pcm_s16le", seconds=60), ".wav")
    assert "60.00 秒" in note and not images


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_sandboxed_worker_forwards_only_valid_originals_in_attachment_order():
    payloads = [
        recording("mp3", "libmp3lame"),
        recording("mov", "aac", video=True),
        recording("ipod", "aac"),
    ]
    refs = [{"kind": "file", "name": "private-note." + ext} for ext in ("MP3", "mov", "m4a")]
    ilink = SimpleNamespace(download_media=AsyncMock(side_effect=payloads))
    originals = []
    parts, frames = asyncio.run(prepare(ilink, refs, originals=originals))
    assert originals == [(1, "mp3", payloads[0]), (2, "video", payloads[1]), (3, "m4a", payloads[2])]
    assert [part["image_numbers"] for part in parts] == [[], list(range(1, 6)), []]
    assert len(frames) == 5 and "private-note" not in str(parts)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_unpaired_audio_fails_closed_and_invalid_audio_is_not_forwarded():
    payload = recording("wav", "pcm_s16le", seconds=59, layout="stereo", rate=44100)
    refs = [{"kind": "file", "name": "note.wav"}]
    ilink = SimpleNamespace(download_media=AsyncMock(side_effect=[payload, payload, b"bogus"]))
    with pytest.raises(MediaError, match="未配对"):
        asyncio.run(prepare(ilink, refs))
    originals = []
    parts, images = asyncio.run(prepare(ilink, refs, originals=originals))
    assert not images and "59.00 秒" in parts[0]["content"] and originals == [(1, "wav", payload)]
    originals = []
    with pytest.raises(MediaError, match="音频"):
        asyncio.run(prepare(ilink, refs, originals=originals))
    assert not originals
