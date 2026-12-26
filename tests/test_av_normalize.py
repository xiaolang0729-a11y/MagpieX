"""Synthetic samples only. No paths or media are fetched from external sources."""

import io
import os
import subprocess

import av
import pytest

from tools import av_normalize as media

pytestmark = pytest.mark.skipif(
    not hasattr(os, "memfd_create")
    or any(not os.path.exists("/usr/bin/" + tool) for tool in ("ffmpeg", "ffprobe", "prlimit")),
    reason="requires the local Linux receiver tools",
)


def sample(options, source=b""):
    with (
        os.fdopen(os.memfd_create("generator"), "w+b") as src,
        os.fdopen(os.memfd_create("synthetic"), "w+b") as dst,
    ):
        src.write(source)
        src.seek(0)
        subprocess.run(
            [
                "/usr/bin/ffmpeg",
                "-cpucount",
                "1",
                "-v",
                "error",
                "-y",
                "-nostdin",
                *options.split(),
                "fd:",
            ],
            env={"LANG": "C"},
            stdin=src,
            stdout=dst,
            check=True,
            timeout=10,
        )
        dst.seek(0)
        return dst.read()


_VIDEO = "-f lavfi -i color=c=green:s=128x64:r=8:d=1.5"
_TONE = "-f lavfi -i sine=frequency=660:sample_rate=16000:duration=0.85"
_TAGS = "-metadata comment=private-test -metadata:s:a handler_name=private-audio"


@pytest.mark.parametrize("codec", ("libx264", "libx265"))
def test_rotate_preserve_sync_and_strip_tags(codec):
    clip = sample(f"{_VIDEO} -itsoffset 0.4 {_TONE} -c:v {codec} -c:a aac -threads 1 {_TAGS} -f mov")
    source = sample("-display_rotation:v:0 90 -f mov -i fd: -c copy -f mov", clip)
    assert b"private-test" in source and b"private-audio" in source
    result = media.normalize(source, "video")
    assert result[4:8] == b"ftyp" and b"private-" not in result
    with av.open(io.BytesIO(source)) as original, av.open(io.BytesIO(result)) as output:
        assert output.streams.video[0].name == original.streams.video[0].name
        assert abs(next(output.decode(video=0)).rotation) == 90
        a, b = original.streams.audio[0], output.streams.audio[0]
        assert a.name == b.name == "aac" and a.start_time * a.time_base == b.start_time * b.time_base
    pcm = media.pcm(result)
    assert not any(pcm[:8000]) and any(pcm[16000:24000])


def test_no_invented_audio_track():
    result = media.normalize(sample(f"{_VIDEO} -c:v libx264 -f mp4"), "video")
    with av.open(io.BytesIO(result)) as output:
        assert not output.streams.audio
    with pytest.raises(ValueError, match="音轨"):
        media.pcm(result)


@pytest.mark.parametrize("kind,fmt", [("wav", "wav"), ("mp3", "mp3"), ("m4a", "mp4")])
def test_audio_only_gets_blank_video_and_mono_pcm(kind, fmt):
    source = sample(f"{_TONE} -ac 2 {_TAGS} -f {fmt}")
    result = media.normalize(source, kind)
    assert b"private-" not in result
    with av.open(io.BytesIO(result)) as output:
        assert len(output.streams.audio) == len(output.streams.video) == 1
        assert output.streams.audio[0].name == "aac"
        assert next(output.decode(video=0)).to_image().getbbox() is None
    pcm = media.pcm(result)
    assert any(pcm) and 0.84 <= len(pcm) / 32000 <= 0.95


def test_reject_wrong_container_codec_or_duration():
    for source, kind in [
        (sample(f"{_TONE} -f wav"), "mp3"),
        (sample(f"{_VIDEO} -c:v mpeg4 -f mp4"), "video"),
        (sample("-f lavfi -i anullsrc=r=8000:cl=mono:d=60.1 -f wav"), "wav"),
        (b"#EXTM3U\nhttps://example.invalid/private-test", "video"),
        (b"private-test", "-anything"),
        (bytes((10 << 20) + 1), "wav"),
    ]:
        with pytest.raises(ValueError, match="无法安全转换") as error:
            media.normalize(source, kind)
        assert "private-test" not in str(error.value)


def test_restricted_child_and_timeout_redaction(monkeypatch):
    def timeout(argv, **kwargs):
        assert argv[0] == "/usr/bin/prlimit" and "--core=0" in argv
        assert argv[argv.index("-protocol_whitelist") + 1] == "fd"
        for flag in ("-use_absolute_path", "-enable_drefs"):
            assert argv[argv.index(flag) + 1] == "0"
        assert argv[argv.index("-f") + 1] == "mov"
        assert kwargs["close_fds"] and kwargs["timeout"] <= 15
        assert kwargs["stderr"] == subprocess.DEVNULL and kwargs["cwd"] == "/"
        assert set(kwargs["env"]) <= {"LANG", "MALLOC_ARENA_MAX"}
        raise subprocess.TimeoutExpired(["private-test"], 15)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(ValueError, match="无法安全转换"):
        media.normalize(b"private-test", "video")
