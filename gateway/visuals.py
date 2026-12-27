"""Decode trusted-size media in the isolated attachment worker, never in the gateway."""

import warnings
from io import BytesIO

_MAX_INPUT = 10 * 1024**2
_MAX_OUTPUT = 900 * 1024
_MAX_PIXELS = 20_000_000
# Includes the 5712 x 4284 stills produced by 24 MP iPhone cameras.
_HEIF_PIXELS = 24_500_000
# WebP decoding retains several full-size buffers in the worker's address space.
_WEBP_PIXELS = 12_000_000
_HEIF_STILL = {b"heic", b"heix"}
_HEIF_EXCLUDED = {b"msf1", b"hevc", b"hevx", b"hevm", b"hevs", b"avif", b"avis"}
# Seek close to the requested points. Avoid a full scan even on clips with long GOPs.
_POINTS = (0, 25, 50, 75, 95)
_BRANDS = {
    b"isom",
    b"iso2",
    b"iso3",
    b"iso4",
    b"iso5",
    b"iso6",
    b"mp41",
    b"mp42",
    b"avc1",
    b"qt  ",
    b"M4V ",
}
_BAD_IMAGE = (
    "图片无法读取。请发送静态 JPEG、PNG（最多 2000 万像素）、HEIC/HEIF（最多 2450 万像素）"
    "或 WebP（最多 1200 万像素）。"
)
_IMAGE_ERRORS = {
    "heif_limit": "图片无法读取。HEIC/HEIF 原图超过 2450 万像素或单边 16384 像素。请从微信「照片」发送缩小版。",
    "heif_sequence": "图片无法读取。请导出为单张静态照片后发送。",
    "heif_brand": "图片无法读取。该文件不属于支持的静态 HEIC/HEIF 编码，请从微信「照片」发送。",
    "heif_decode": "图片无法读取。HEIC/HEIF 主图解码失败，请从微信「照片」发送或转换成 JPEG。",
    "heif_memory": "图片无法读取。HEIC/HEIF 解码所需内存过大，请从微信「照片」发送缩小版。",
}
_BAD_VIDEO = "视频无法读取。请发送 60 秒内的 MP4 或 MOV，使用 H.264 或 HEVC，分辨率不超过 1080p。"
_BAD_AUDIO = (
    "音频无法读取。请发送 60 秒内的单声道或双声道 MP3、M4A（AAC）或 WAV（PCM），不含封面或其他轨道。"
)
_AUDIO_FORMATS = {
    ".m4a": ("mov", ("aac",)),
    ".mp3": ("mp3", ("mp3", "mp3float")),
    ".wav": ("wav", ("pcm_u8", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le")),
}


class ImageFailure(ValueError):
    """Only predefined categories and messages may cross the sandbox boundary."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(_IMAGE_ERRORS[reason])


def _encode(rgb, limit):
    # Re-encode only pixels. No EXIF, comments, thumbnails, ICC profiles or filenames.
    rgb.info.clear()
    for quality in (90, 80, 68, 52, 45):
        output = BytesIO()
        rgb.save(output, format="JPEG", quality=quality)
        if output.tell() <= limit:
            return output.getvalue()
        if quality <= 68:
            rgb.thumbnail((max(1, rgb.width * 3 // 4), max(1, rgb.height * 3 // 4)))
    raise ValueError


def _open_image(payload):
    from PIL import Image

    if payload[4:8] != b"ftyp":
        return Image.open(BytesIO(payload), formats=("JPEG", "PNG", "WEBP"))

    # Bound the brand list and distinguish HEVC stills from timed sequences, AVIF and movies.
    size = int.from_bytes(payload[:4], "big")
    major = payload[8:12]
    if not 16 <= size <= min(len(payload), 1024) or size % 4 or major not in _HEIF_STILL | {b"mif1"}:
        raise ImageFailure("heif_brand")
    brands = {payload[i : i + 4] for i in range(16, size, 4)} | {major}
    if not brands & _HEIF_STILL or brands & _HEIF_EXCLUDED:
        raise ImageFailure("heif_brand")

    # This worker handles one file. Keep libheif's security limits, skip auxiliary
    # surfaces and decode tiles serially within the existing address-space cap.
    from pillow_heif import HeifImageFile, options

    options.DECODE_THREADS = 0
    options.THUMBNAILS = options.DEPTH_IMAGES = options.AUX_IMAGES = False
    return HeifImageFile(BytesIO(payload))


def _image(payload):
    from PIL import Image, ImageOps

    with _open_image(payload) as image:
        limit = {"HEIF": _HEIF_PIXELS, "WEBP": _WEBP_PIXELS}.get(image.format, _MAX_PIXELS)
        if image.width * image.height > limit or max(image.size) > 16384:
            if image.format == "HEIF":
                raise ImageFailure("heif_limit")
            raise ValueError
        if getattr(image, "is_animated", False):
            if image.format == "HEIF":
                raise ImageFailure("heif_sequence")
            raise ValueError
        if image.format == "HEIF":
            # libheif may revise dimensions at decode time. Refuse inconsistent headers.
            declared = image.size
            image.load()
            if image.size != declared:
                raise ValueError
        image.thumbnail((1920, 1920), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(image, in_place=True)
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            rgb = Image.new("RGB", image.size, "white")
            rgb.paste(rgba, mask=rgba.getchannel("A"))
        else:
            rgb = image.convert("RGB")
        return "图片已转成 JPEG，可能经过缩放。", [_encode(rgb, _MAX_OUTPUT)]


def _deny_external_io(*_args):
    raise ValueError


def _check_dimensions(width, height):
    small, large = sorted((width, height))
    if small < 1 or small > 1080 or large > 1920:
        raise ValueError


def _frame_jpeg(frame, compact):
    ratio = min(1, (480 if compact else 960) / max(frame.width, frame.height))
    rgb = frame.to_image(
        width=max(1, round(frame.width * ratio)), height=max(1, round(frame.height * ratio)), threads=1
    )
    if frame.rotation in (90, -90, 180, -180):
        rgb = rgb.rotate(frame.rotation, expand=True)
    return _encode(rgb, _MAX_OUTPUT // len(_POINTS))


def _sample(container, stream, preview):
    seconds = stream.time_base
    duration = stream.duration
    start = stream.start_time or 0
    if not seconds or not duration or seconds <= 0 or not 0 < duration * seconds <= 60:
        raise ValueError
    note = f"原视频约 {float(duration * seconds):.2f} 秒。" + _tracks(container)
    # For paired originals, seek to a nearby independently decodable frame
    # instead of decoding long GOPs again on the gateway. Tiny low-rate clips
    # retain richer fallback previews at negligible cost.
    compact = preview == "poster" or (
        preview == "paired"
        and (
            duration * seconds > 2 or max(stream.width, stream.height) > 320 or not 0 < stream.frames <= 30
        )
    )
    points = _POINTS
    if compact:
        points = (0,) if preview == "poster" else (0, 80)
    frames, times = [], []
    previous = None
    for percent in points:
        target = start + duration * percent // 100
        container.seek(target, stream=stream, backward=True)
        # A sparse index may land too early. Report the actual sampled timestamps only.
        frame = None
        for count, candidate in enumerate(container.decode(stream), 1):
            if candidate.pts is not None and start <= candidate.pts < start + duration:
                _check_dimensions(candidate.width, candidate.height)
                frame = candidate
                if compact or frame.pts >= target:
                    break
            if count >= 90:
                break
        if frame is None or (previous is not None and frame.pts <= previous):
            continue
        previous = frame.pts
        times.append(f"{float((frame.pts - start) * seconds):.2f} 秒")
        frames.append(_frame_jpeg(frame, compact))
    if not frames:
        raise ValueError
    if compact:
        note += "仅附一张无声预览。" if len(frames) == 1 else "仅附两张无声预览。"
    return note + "预览图抽帧时间为 " + "、".join(times) + "。预览未读取音轨，可能遗漏帧间内容。", frames


def _tracks(container):
    # Descriptors alone cannot establish whether an audio track is audible.
    # Keep the preview useful if FFmpeg could not determine a track's duration.
    tracks = container.streams.audio
    if not tracks:
        return "未检测到音轨。"
    durations = []
    for track in tracks:
        if not track.duration or not track.time_base or track.duration <= 0 or track.time_base <= 0:
            continue
        duration = track.duration * track.time_base
        # Allow for encoder delay at the end of a 60-second clip.
        if duration > 60.25:
            raise ValueError
        durations.append(f"{float(duration):.2f} 秒")
    detail = "约 " + "、".join(durations) if len(durations) == len(tracks) else "时长未知"
    return f"检测到 {len(tracks)} 条音轨（{detail}），是否有声需听取音频确认。"


def _open_media(payload, demuxer, codecs):
    import av

    # No protocol URLs, playlist auto-detection, external tracks or arbitrary decoders.
    # The in-memory top-level AVIO context requires no enabled protocols.
    options = {
        "protocol_whitelist": "none",
        "codec_whitelist": ",".join(codecs),
        "max_streams": "8",
        "probesize": "262144",
        "analyzeduration": "500000",
        "max_probe_packets": "48",
    }
    if demuxer == "mov":
        options.update(enable_drefs="0", use_absolute_path="0")
    return av.open(
        BytesIO(payload),
        mode="r",
        format=demuxer,
        io_open=_deny_external_io,
        timeout=3.0,
        container_options=options,
        options={"threads": "1", "max_pixels": str(1920 * 1088)},
    )


def _video(payload, preview):
    if len(payload) < 16 or payload[4:8] != b"ftyp" or payload[8:12] not in _BRANDS:
        raise ValueError
    import av

    with _open_media(payload, "mov", ("h264", "hevc", "aac")) as container:
        if container.duration is not None and not 0 < container.duration <= 60.25 * av.time_base:
            raise ValueError
        (stream,) = container.streams.video
        codec = stream.codec_context
        if stream.disposition & av.stream.Disposition.attached_pic or codec.name not in ("h264", "hevc"):
            raise ValueError
        _check_dimensions(codec.width, codec.height)
        codec.thread_count = 1
        codec.options = {"max_pixels": str(1920 * 1088)}
        return _sample(container, stream, preview)


def _audio(payload, kind):
    demuxer, codecs = _AUDIO_FORMATS[kind]
    if len(payload) < 16:
        raise ValueError
    match demuxer:
        case "mov":
            if payload[4:8] != b"ftyp" or payload[8:12] not in _BRANDS | {b"M4A "}:
                raise ValueError
        case "wav":
            if (
                payload[:4] != b"RIFF"
                or payload[8:12] != b"WAVE"
                or int.from_bytes(payload[4:8], "little") > len(payload) - 8
            ):
                raise ValueError
        case "mp3":
            if payload[:3] != b"ID3" and not (payload[0] == 0xFF and payload[1] & 0xE6 == 0xE2):
                raise ValueError

    with _open_media(payload, demuxer, codecs) as container:
        (stream,) = container.streams.audio
        codec = stream.codec_context
        channels = codec.channels
        if len(container.streams) != 1 or codec.name not in codecs or channels not in (1, 2):
            raise ValueError
        rate = codec.sample_rate
        if not 8000 <= rate <= 96000:
            raise ValueError
        if stream.duration is not None and not 0 < stream.duration * stream.time_base <= 60:
            raise ValueError
        codec.thread_count = 1
        samples = 0
        # Count actual samples in the sandbox. Do not trust metadata duration,
        # and do not forward compressed headers, filenames or tags as text.
        for frame in container.decode(stream):
            if frame.sample_rate != rate or frame.layout.nb_channels != channels or frame.samples <= 0:
                raise ValueError
            samples += frame.samples
            if samples > rate * 60:
                raise ValueError
        if not samples:
            raise ValueError
        return f"音频约 {samples / rate:.2f} 秒，{channels} 声道。本说明不含听写内容。", []


def extract_visual(payload: bytes, kind: str, *, preview="full") -> tuple[str, list[bytes]]:
    """Return bounded metadata-free JPEGs and fixed descriptions, without raw errors."""
    if kind not in ("image", "video") and kind not in _AUDIO_FORMATS:
        raise ValueError("不支持此媒体类型。")
    if not isinstance(payload, bytes) or len(payload) > _MAX_INPUT:
        raise ValueError("请发送不超过 10 MiB 的图片、视频或音频。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            if kind in _AUDIO_FORMATS:
                return _audio(payload, kind)
            return _image(payload) if kind == "image" else _video(payload, preview)
    except ImageFailure:
        raise
    except Exception as exc:  # noqa: BLE001 - redact all third-party decoder errors
        if kind == "image" and payload[4:8] == b"ftyp":
            if isinstance(exc, MemoryError) or (
                isinstance(exc, RuntimeError) and str(exc).startswith("Memory allocation error:")
            ):
                raise ImageFailure("heif_memory") from None
            raise ImageFailure("heif_decode") from None
        # Library diagnostics may contain raw data, paths or untrusted metadata.
        error = {"image": _BAD_IMAGE, "video": _BAD_VIDEO}.get(kind, _BAD_AUDIO)
        raise ValueError(error) from None
