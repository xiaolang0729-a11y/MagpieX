"""Output validation uses only in-memory synthetic clips and synthetic tags."""

import asyncio
import zipfile
from io import BytesIO

import av
import pytest
from test_audio_track import recording
from test_visuals import clip

from gateway.av_output import validate_av
from gateway.office_result import validated


@pytest.mark.parametrize(
    "ext,fmt,codec",
    [
        ("mp3", "mp3", "libmp3lame"),
        ("wav", "wav", "pcm_s16le"),
        ("m4a", "ipod", "aac"),
        ("aac", "adts", "aac"),
        ("flac", "flac", "flac"),
        ("ogg", "ogg", "libopus"),
        ("opus", "ogg", "libopus"),
    ],
)
def test_audio_container_and_final_packet(ext, fmt, codec):
    source = recording(fmt, codec, rate=48000, layout="stereo")
    assert validate_av(source, ext)
    assert asyncio.run(validated("result." + ext, source))
    for corrupted in (source[:-1], source[: len(source) // 2]):
        with pytest.raises(ValueError):
            validate_av(corrupted, ext)
    with pytest.raises(ValueError):
        validate_av(source, "wav" if ext != "wav" else "mp3")


@pytest.mark.parametrize(
    "ext,fmt,codec",
    [
        ("mp4", "mp4", "libx264"),
        ("mov", "mov", "libx264"),
        ("avi", "avi", "mpeg4"),
        ("mkv", "matroska", "libx264"),
        ("webm", "webm", "libvpx-vp9"),
    ],
)
def test_video_container_and_end(ext, fmt, codec):
    source = clip(codec=codec, fmt=fmt)
    assert validate_av(source, ext)
    assert asyncio.run(validated("result." + ext, source))
    with pytest.raises(ValueError):
        validate_av(source[:-1], ext)
    with pytest.raises(ValueError):
        validate_av(source, "mov" if ext == "mp4" else "mp4")


def test_rejects_untrusted_sources_and_external_tracks():
    source = recording("mp4", "aac", video=True)
    assert validate_av(source, "mp4")
    external = source.replace(b"url \0\0\0\1", b"url \0\0\0\0")
    assert source != external
    for content, kind in [
        (external, "mp4"),
        (source, "m4a"),
        (recording("mp4", "aac"), "mp4"),
        (b"#EXTM3U\n#EXTINF:1,\nhttps://invalid.example/media.aac", "aac"),
        (b"not media" * 100, "mkv"),
        (b"RIFF1234WAVE", "wav"),
        (b"ID3" + bytes(100), "mp3"),
        (b"", "mp3"),
        (b"abc", "unknown"),
    ]:
        with pytest.raises(ValueError):
            validate_av(content, kind)


def test_rejects_archive_inside_an_otherwise_playable_container():
    # A valid RIFF data length and a decodable track alone do not rule out a ZIP.
    source = recording("wav", "pcm_s16le")
    extra = BytesIO()
    with zipfile.ZipFile(extra, "w") as archive:
        archive.writestr("example.txt", "synthetic")
    chunk = extra.getvalue()
    payload = source + b"JUNK" + len(chunk).to_bytes(4, "little") + chunk
    payload = payload[:4] + (len(payload) - 8).to_bytes(4, "little") + payload[8:]
    assert not asyncio.run(validated("result.wav", payload))


def tagged_mp3(frame_id, value):
    audio = recording("mp3", "libmp3lame", rate=48000)
    original_size = sum(b << (7 * i) for i, b in enumerate(reversed(audio[6:10])))
    frame = frame_id + len(value).to_bytes(4) + bytes(2) + value
    size = bytes(len(frame) >> n & 127 for n in (21, 14, 7, 0))
    return b"ID3\3\0\0" + size + frame + audio[original_size + 10 :]


def test_lyrics_allowed_but_not_embedded_payloads_or_sensitive_tags():
    header = b"\1zho\xff\xfe\x00\x00"
    assert validate_av(tagged_mp3(b"USLT", header + "合成音频测试".encode("utf-16")), "mp3")
    for frame_id, value in (
        (b"USLT", header + "password=not-a-real-password".encode("utf-16")),
        (b"TIT2", b"\0access_token=example"),
        (b"GEOB", b"\0example"),
        (b"WXXX", b"\0https://invalid.example"),
    ):
        with pytest.raises(ValueError):
            validate_av(tagged_mp3(frame_id, value), "mp3")


def test_unreasonable_streams_dimensions_duration_and_metadata():
    with pytest.raises(ValueError):
        validate_av(clip(size=(1936, 48), frames=2), "mp4")
    with pytest.raises(ValueError):
        validate_av(recording("wav", "pcm_s16le", seconds=601, rate=8000), "wav")
    with pytest.raises(ValueError):
        validate_av(recording("wav", "pcm_s16le", rate=4000), "wav")
    with pytest.raises(ValueError):
        validate_av(clip(frames=302, rate=1), "mp4")

    def multiple_streams_or_secret(count):
        buf = BytesIO()
        with av.open(buf, "w", format="mp4") as mux:
            if count == 1:
                mux.metadata["comment"] = "password=not-a-real-password"
            tracks = [mux.add_stream("aac", rate=48000) for _ in range(count)]
            for track in tracks:
                frame = av.AudioFrame("s16", "stereo", 2048)
                frame.sample_rate = 48000
                frame.planes[0].update(bytes(frame.planes[0].buffer_size))
                mux.mux(track.encode(frame))
                mux.mux(track.encode())
        return buf.getvalue()

    for count in (1, 2):
        with pytest.raises(ValueError):
            validate_av(multiple_streams_or_secret(count), "m4a")
