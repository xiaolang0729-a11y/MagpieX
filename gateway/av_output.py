"""Inspect short, self-contained media files in the offline result worker only."""

import re
import zipfile
from io import BytesIO

import av

from .policy import looks_sensitive
from .visuals import _AUDIO_FORMATS, _BRANDS, _check_dimensions, _open_media

_PCM = _AUDIO_FORMATS[".wav"][1]
_MP3 = _AUDIO_FORMATS[".mp3"][1]
# Explicit demuxer and codecs only. No generic format probing or playlist demuxers.
_AUDIO = {
    **{name[1:]: value for name, value in _AUDIO_FORMATS.items()},
    "aac": ("aac", ("aac",)),
    "flac": ("flac", ("flac",)),
    "ogg": ("ogg", ("opus", "vorbis", "flac")),
    "opus": ("ogg", ("opus",)),
}
_VIDEO = {
    "mp4": ("mov", ("h264", "hevc", "mpeg4", "aac", *_MP3)),
    "mov": ("mov", ("h264", "hevc", "mpeg4", "aac", *_PCM)),
    "webm": ("matroska", ("vp8", "vp9", "opus", "vorbis")),
    "mkv": ("matroska", ("h264", "hevc", "vp8", "vp9", "aac", "opus", "vorbis", "flac", *_MP3)),
    "avi": ("avi", ("h264", "mpeg4", "mjpeg", *_MP3, *_PCM)),
}


def _require(ok):
    if not ok:
        raise ValueError("Invalid media result")


def _safe_text(value):
    _require(
        not looks_sensitive(value) and not re.search(r"://|javascript:|<script\b", value, re.IGNORECASE)
    )


def _metadata(tags):
    _require(len(tags) <= 128)
    for key, value in tags.items():
        _require(len(key) <= 256 and len(value) <= 65536)
        _safe_text(f"{key}={value}")


def _syncsafe(data):
    _require(len(data) == 4 and max(data) < 128)
    return sum(b << (7 * n) for n, b in enumerate(reversed(data)))


def _mp3_start(raw):
    # Only text/lyrics ID3v2.3 or v2.4. Reject URLs, pictures, private and binary frames
    # even when the decoder does not expose the corresponding tags as metadata.
    if not raw.startswith(b"ID3"):
        return 0
    _require(raw[3] in (3, 4) and raw[5] == 0)
    end = 10 + _syncsafe(raw[6:10])
    _require(end < len(raw) and end <= 256 * 1024)
    pos = 10
    while pos < end and raw[pos]:
        frame = raw[pos : pos + 4]
        _require(re.fullmatch(rb"T[A-Z0-9]{3}|COMM|USLT|SYLT", frame))
        _require(raw[pos + 8 : pos + 10] == bytes(2))
        size = raw[pos + 4 : pos + 8]
        size = _syncsafe(size) if raw[3] == 4 else int.from_bytes(size)
        pos += 10
        _require(0 < size <= 65536 and pos + size <= end)
        # Expose ASCII runs and UTF-16 ASCII characters even in timed lyrics.
        _safe_text(raw[pos : pos + size].replace(b"\0", b"").decode("utf-8", "ignore"))
        pos += size
    _require(not any(raw[pos:end]))
    return end


def _movie(raw, ext):
    brand = raw[8:12]
    _require(raw[4:8] == b"ftyp" and brand in _BRANDS | {b"M4A "})
    _require((brand == b"qt  ") == (ext == "mov") and (brand != b"M4A " or ext == "m4a"))
    # Self-contained, non-fragmented exports with a finite length, no external references.
    pos = 0
    seen = set()
    while pos < len(raw):
        size, kind = int.from_bytes(raw[pos : pos + 4]), raw[pos + 4 : pos + 8]
        if size == 1:
            size = int.from_bytes(raw[pos + 8 : pos + 16])
            _require(size >= 16)
        _require(kind in (b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide"))
        _require(8 <= size <= len(raw) - pos)
        if kind == b"moov":
            header = raw[pos : pos + size]
            # Only the self-contained reference emitted by ordinary desktop/FFmpeg exports.
            expected = bytes.fromhex("00000000000000010000000c75726c2000000001")
            _require(b"dref" in header)
            _require(all(header[m.end() : m.end() + 20] == expected for m in re.finditer(b"dref", header)))
        seen.add(kind)
        pos += size
    _require({b"mdat", b"moov"} <= seen)


def _header(raw, ext, demuxer):
    if demuxer == "mov":
        _movie(raw, ext)
    elif demuxer in ("wav", "avi"):
        _require(raw[:4] == b"RIFF" and raw[8:12] == (b"WAVE" if ext == "wav" else b"AVI "))
        _require(int.from_bytes(raw[4:8], "little") == len(raw) - 8)
    elif demuxer == "mp3":
        pos = _mp3_start(raw)
        _require(raw[pos] == 255 and raw[pos + 1] & 0xE6 == 0xE2)
    elif demuxer == "aac":
        # ADTS streams have independent frame lengths, without a container total.
        pos = 0
        while pos < len(raw):
            _require(raw[pos] == 255 and raw[pos + 1] & 0xF6 == 0xF0)
            size = (int.from_bytes(raw[pos + 3 : pos + 6]) >> 5) & 0x1FFF
            _require(7 <= size <= len(raw) - pos)
            pos += size
    elif demuxer == "flac":
        _require(raw.startswith(b"fLaC"))
    elif demuxer == "ogg":
        last = raw.rfind(b"OggS")
        _require(raw.startswith(b"OggS") and raw[last + 5] & 4)
        body = last + 27 + raw[last + 26]
        _require(body + sum(raw[last + 27 : body]) == len(raw))
    elif demuxer == "matroska":
        _require(raw.startswith(b"\x1aE\xdf\xa3"))
        _require((b"\x42\x82\x84webm" if ext == "webm" else b"\x42\x82\x88matroska") in raw[:128])
        # The Segment size is an EBML variable-length integer. Require a finalized file.
        pos = raw.index(b"\x18\x53\x80\x67", 4, 256) + 4
        width = 9 - raw[pos].bit_length()
        _require(width <= 8)
        size = int.from_bytes(raw[pos : pos + width]) - (1 << (7 * width))
        _require(pos + width + size == len(raw))


def _mp3_packet(raw, packet):
    # FFmpeg can decode a partial final Layer III frame without reporting an error.
    pos = packet.pos
    _require(pos is not None and pos >= 0 and packet.size >= 4)
    version = (raw[pos + 1] >> 3) & 3
    fields = raw[pos + 2]
    _require(version != 1 and fields >> 4 not in (0, 15) and fields & 12 != 12)
    rates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
    if version != 3:
        rates = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
    hz = (44100, 48000, 32000)[(fields >> 2) & 3] // {3: 1, 2: 2, 0: 4}[version]
    size = (144000 if version == 3 else 72000) * rates[fields >> 4] // hz + ((fields >> 1) & 1)
    _require(packet.size == size)


def _inspect(raw, ext):
    video = ext in _VIDEO
    demuxer, codecs = (_VIDEO if video else _AUDIO)[ext]
    _header(raw, ext, demuxer)
    limit = 300 if video else 600
    with _open_media(raw, demuxer, codecs) as container:
        _metadata(container.metadata)
        streams = container.streams
        _require(len(streams.video) == int(video) and len(streams.audio) in ((0, 1) if video else (1,)))
        _require(len(streams) == int(video) + len(streams.audio))
        if container.duration is not None and ext != "aac":
            _require(0 < container.duration <= (limit + 0.25) * av.time_base)
        for stream in streams:
            _metadata(stream.metadata)
            codec = stream.codec_context
            _require(codec.name in codecs and not stream.disposition & av.stream.Disposition.attached_pic)
            codec.thread_count = 1
            if stream.type == "audio":
                _require(codec.channels in (1, 2) and 8000 <= codec.sample_rate <= 96000)
            else:
                _check_dimensions(codec.width, codec.height)
                _require(stream.average_rate and 0 < stream.average_rate <= 120)
                codec.options = {"max_pixels": str(1920 * 1088)}

        samples = pictures = 0
        for count, packet in enumerate(container.demux(), 1):
            _require(count <= 100000 and not packet.is_corrupt and packet.stream in streams)
            if packet.size and ext == "mp3":
                _mp3_packet(raw, packet)
            if packet.pts is not None and packet.time_base:
                _require(packet.pts * packet.time_base <= limit + 0.25)
            # Decode all audio. For video check a real opening frame, then inspect
            # the remaining packets without decoding a whole movie on the gateway.
            if pictures and packet.stream.type == "video":
                continue
            for frame in packet.decode():
                _require(not frame.is_corrupt)
                if isinstance(frame, av.VideoFrame):
                    _check_dimensions(frame.width, frame.height)
                    pictures += 1
                else:
                    codec = packet.stream.codec_context
                    _require(
                        frame.sample_rate == codec.sample_rate
                        and frame.layout.nb_channels == codec.channels
                    )
                    samples += frame.samples
                    _require(samples <= codec.sample_rate * (limit + 0.1))
        _require(bool(samples) == bool(streams.audio) and bool(pictures) == video)
        if ext == "flac":
            _require(samples == streams.audio[0].duration)


def validate_av(raw: bytes, ext: str) -> bool:
    """Validate in a capped, seccomp-restricted worker. Never return decoder details."""
    _require(isinstance(raw, bytes) and 16 <= len(raw) <= 20 << 20)
    try:
        _require(not zipfile.is_zipfile(BytesIO(raw)))
        _inspect(raw, ext)
    except (ValueError, OSError, av.error.FFmpegError, TypeError, IndexError, KeyError, OverflowError):
        raise ValueError("Invalid media result") from None
    return True
