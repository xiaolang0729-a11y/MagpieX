"""Only the paired receiver may trade detailed previews for a faster original handoff."""

import asyncio
import sys
from fractions import Fraction
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from test_visuals import clip

from gateway import visuals
from gateway.media_pipeline import MediaError, extract, prepare


def test_compact_sampler_uses_actual_nearby_pts_and_skips_forward_decode(monkeypatch):
    stream = SimpleNamespace(time_base=Fraction(1, 10), duration=100, start_time=55)
    targets = []

    def seek(target, *, stream, backward):
        assert stream.start_time == 55 and backward
        targets.append(target)

    def decode(_):
        yield SimpleNamespace(pts=55 if len(targets) == 1 else 125, width=640, height=360)
        pytest.fail("paired previews must not decode up to the requested timestamp")

    source = SimpleNamespace(streams=SimpleNamespace(audio=[]), seek=seek, decode=decode)
    monkeypatch.setattr(visuals, "_frame_jpeg", lambda frame, compact: (frame.pts, compact))
    note, frames = visuals._sample(source, stream, "paired")
    assert targets == [55, 135] and frames == [(55, True), (125, True)]
    assert "0.00 秒、7.00 秒" in note and "8.00 秒" not in note
    assert "未检测到音轨" in note and "预览未读取音轨" in note


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_paired_original_sent_unchanged_with_small_previews_and_unpaired_still_detailed():
    video = clip(frames=40, rate=10, size=(640, 360), rotation=90)
    link = SimpleNamespace(download_media=AsyncMock(return_value=video))
    refs = [{"kind": "video"}]
    originals = []
    parts, images = asyncio.run(prepare(link, refs, originals=originals))
    assert originals == [(1, "video", video)]
    assert 1 <= len(images) <= 2
    assert parts[0]["image_numbers"] == list(range(1, len(images) + 1))
    assert "无声预览" in parts[0]["content"] and "private-note" not in str(parts)
    for picture in images:
        with Image.open(BytesIO(picture)) as frame:
            assert frame.size == (270, 480) and not frame.getexif()
    _, full = asyncio.run(prepare(link, refs))
    assert len(full) == 5 and sum(map(len, full)) > sum(map(len, images))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_three_original_videos_receive_exactly_one_poster_each():
    video = clip()
    link = SimpleNamespace(download_media=AsyncMock(return_value=video))
    originals = []
    parts, images = asyncio.run(prepare(link, [{"kind": "video"}] * 3, originals=originals))
    assert len(images) == 3
    for i, part in enumerate(parts, 1):
        assert part["image_numbers"] == [i] and "仅附一张" in part["content"]
        assert originals[i - 1] == (i, "video", video)


@pytest.mark.parametrize("mode", ["paired", "poster"])
def test_compact_modes_keep_duration_surface_and_codec_checks(mode):
    for payload in (clip(frames=61, rate=1), clip(size=(1936, 64), frames=1), clip(codec="mpeg4")):
        with pytest.raises(ValueError, match="视频"):
            visuals.extract_visual(payload, "video", preview=mode)


def test_preview_modes_are_fixed_and_video_only():
    for kind, mode in [("video", "--help"), ("image", "paired"), (".mp3", "poster")]:
        with pytest.raises(MediaError, match="无法安全解析"):
            asyncio.run(extract(b"not a media file", kind, preview=mode))
