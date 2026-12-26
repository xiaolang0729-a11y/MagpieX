"""Offline adapter for the dedicated Codex receiver (Linux, FFmpeg 7+).

All data crosses seekable anonymous descriptors. No caller-supplied URL, path,
filter, codec name, metadata or command-line option is passed to a child.
"""

import json
import math
import os
import subprocess

_IN = 10 << 20
_OUT = 16 << 20
_FORMATS = {"video": "mov", "m4a": "mov", "wav": "wav", "mp3": "mp3"}
_WAV = ("pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le")
_AUDIO = {"m4a": ("aac",), "mp3": ("mp3",), "wav": _WAV}
_MOV_AUDIO = ("aac", "mp3", "alac", *_WAV)
_CODECS = ",".join(("h264", "hevc", "mp3float", *_MOV_AUDIO))
_BASE = ["-v", "error", "-cpucount", "1", "-max_alloc", str(64 << 20)]
_FFMPEG = ["/usr/bin/ffmpeg", *_BASE, "-nostdin", "-filter_threads", "1", "-xerror", "-y"]


def _run(argv, payload, limit):
    # stdin/stdout are seekable with fd: (unlike pipe:). The OS bounds the output
    # file even when probe data, packet timing or a decoder is pathological.
    with (
        os.fdopen(os.memfd_create("av-in"), "w+b") as src,
        os.fdopen(os.memfd_create("av-out"), "w+b") as dst,
    ):
        src.write(payload)
        src.seek(0)
        subprocess.run(
            [
                "/usr/bin/prlimit",
                "--cpu=10",
                "--as=536870912",
                "--nofile=32",
                "--core=0",
                f"--fsize={limit}",
                "--",
                *argv,
            ],
            stdin=src,
            stdout=dst,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={"LANG": "C", "MALLOC_ARENA_MAX": "2"},
            close_fds=True,
            timeout=15,
            check=True,
        )
        dst.seek(0)
        result = dst.read(limit + 1)
        if not 0 < len(result) <= limit:
            raise ValueError
        return result


def _input(kind):
    fmt = _FORMATS[kind]
    mov = ["-enable_drefs", "0", "-use_absolute_path", "0", "-ignore_chapters", "1"] if fmt == "mov" else []
    return [
        "-f",
        fmt,
        "-protocol_whitelist",
        "fd",
        "-codec_whitelist",
        _CODECS,
        "-max_streams",
        "8",
        "-threads",
        "1",
        "-max_pixels",
        str(1920 * 1088),
        *mov,
        "-i",
        "fd:",
    ]


def _inspect(payload, kind):
    entries = (
        "format=duration:stream=codec_type,codec_name,width,height,duration,channels,sample_rate"
        ":stream_disposition=attached_pic"
    )
    info = json.loads(
        _run(
            [
                "/usr/bin/ffprobe",
                *_BASE,
                "-of",
                "json",
                "-show_entries",
                entries,
                *_input(kind),
            ],
            payload,
            64 << 10,
        )
    )
    video = [s for s in info["streams"] if s["codec_type"] == "video"]
    audio = [s for s in info["streams"] if s["codec_type"] == "audio"]
    # Some compressed audio has packet padding. The muxer also cuts at 60 s.
    padding = 0.25 if kind in ("video", "mp3") else 0
    duration = float(info["format"]["duration"])
    if not 0 < duration <= 60 + padding:
        raise ValueError
    if kind == "video":
        (track,) = video
        small, large = sorted((track["width"], track["height"]))
        if (
            track["codec_name"] not in ("h264", "hevc")
            or track["disposition"]["attached_pic"]
            or not 0 < small <= 1080
            or large > 1920
            or not 0 < float(track["duration"]) <= 60
        ):
            raise ValueError
        if not audio:
            return None, duration
    elif len(audio) != 1 or len(info["streams"]) != 1:
        raise ValueError
    sound = audio[0]
    if (
        sound["codec_name"] not in _AUDIO.get(kind, _MOV_AUDIO)
        or not 8000 <= int(sound["sample_rate"]) <= 96000
        or not 1 <= sound["channels"] <= (8 if kind == "video" else 2)
    ):
        raise ValueError
    return sound["codec_name"], duration


def _convert(payload, kind, raw):
    if not isinstance(payload, bytes) or not 0 < len(payload) <= (_OUT if raw else _IN):
        raise ValueError
    sound, duration = _inspect(payload, kind)
    cmd = [*_FFMPEG, *_input(kind)]
    if raw:
        if not sound:
            raise ValueError
        # Retain silence before a late track so ASR timestamps match the video.
        cmd.extend(
            [
                "-map",
                "0:a:0",
                "-vn",
                "-af",
                "aresample=16000:async=1:first_pts=0",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-threads",
                "1",
                "-t",
                "60",
                "-f",
                "s16le",
                "fd:",
            ]
        )
        return _run(cmd, payload, 60 * 16000 * 2)
    if kind == "video":
        # Stream copy preserves keyframes, the display matrix and A/V offsets.
        cmd.extend(["-map", "0:V:0", "-map", "0:a:0?", "-c:v", "copy"])
    else:
        # The video tool requires an MP4/WebM. Never synthesize an audio track.
        # Round up to include the last audio packet, even for sub-frame clips.
        milliseconds = min(60000, math.ceil(duration * 1000))
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"color=c=black:s=128x128:r=25:d={milliseconds}ms",
                "-map",
                "1:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "zerolatency",
            ]
        )
    if sound == "aac":
        cmd.extend(["-c:a", "copy"])
    elif sound:
        cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    cmd.extend(
        [
            "-map_metadata",
            "-1",
            "-map_metadata:s",
            "-1",
            "-map_chapters",
            "-1",
            "-sn",
            "-dn",
            "-fflags",
            "+bitexact",
            "-threads",
            "1",
            "-t",
            "60",
            "-f",
            "mp4",
            "fd:",
        ]
    )
    output = _run(cmd, payload, _OUT)
    if output[4:8] != b"ftyp" or _inspect(output, "video")[0] != ("aac" if sound else None):
        raise ValueError
    return output


def normalize(payload: bytes, kind: str) -> bytes:
    """Return one MP4 with the original video (or a blank for audio) and first audio track."""
    try:
        return _convert(payload, kind, False)
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
        raise ValueError("无法安全转换这段媒体。") from None


def pcm(mp4: bytes) -> bytes:
    """Return signed 16-bit, little-endian, 16 kHz mono PCM for offline ASR."""
    try:
        return _convert(mp4, "video", True)
    except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
        raise ValueError("无法读取音轨。") from None
