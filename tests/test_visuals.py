"""In-memory, offline fixtures. The video encoder is used only to create test inputs."""

from io import BytesIO
from unittest.mock import Mock

import av
import pytest
from PIL import Image

from gateway.visuals import extract_visual


def picture(image, fmt="PNG", **options):
    b = BytesIO()
    image.save(b, format=fmt, **options)
    return b.getvalue()


def clip(*, frames=10, rate=5, codec="libx264", fmt="mp4", rotation=0, size=(128, 64)):
    b = BytesIO()
    with av.open(b, mode="w", format=fmt) as output:
        output.metadata["comment"] = "private-note"
        stream = output.add_stream(codec, rate=rate)
        stream.cctx.width, stream.cctx.height = size
        stream.cctx.pix_fmt = "yuv420p"
        stream.cctx.thread_count = 1
        if codec == "libx264":
            stream.cctx.options = {"preset": "ultrafast"}
        stream.set_display_rotation(rotation)
        for n in range(frames):
            img = Image.new("RGB", size, (n * 20 % 255, 50, 40))
            for packet in stream.encode(av.VideoFrame.from_image(img)):
                output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    return b.getvalue()


@pytest.mark.parametrize("fmt", ("PNG", "JPEG", "WEBP"))
def test_oriented_static_image_is_reencoded_without_metadata(fmt):
    src = Image.new("RGB", (120, 80), "blue")
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private-note"
    note, (jpeg,) = extract_visual(picture(src, fmt, exif=exif.tobytes()), "image")
    assert "JPEG" in note and "private-note" not in note
    assert b"private-note" not in jpeg
    with Image.open(BytesIO(jpeg)) as out:
        assert out.format == "JPEG" and out.mode == "RGB" and out.size == (80, 120)
        assert not out.getexif() and not out.info.get("icc_profile")


def test_transparent_pixels_are_composited_on_white():
    src = Image.new("RGBA", (24, 12), (20, 30, 45, 0))
    _, (jpeg,) = extract_visual(picture(src), "image")
    with Image.open(BytesIO(jpeg)) as out:
        assert min(out.getpixel((10, 10))) > 245


def test_noisy_input_scaled_to_output_budget():
    src = Image.effect_noise((2200, 2000), 100)
    _, (jpeg,) = extract_visual(picture(src), "image")
    assert len(jpeg) <= 900 * 1024
    with Image.open(BytesIO(jpeg)) as out:
        assert max(out.size) <= 1920


def test_reject_animated_png_and_oversized_surfaces():
    animated = picture(
        Image.new("RGB", (8, 8), "green"), save_all=True, append_images=[Image.new("RGB", (8, 8), "yellow")]
    )
    for image in (animated, picture(Image.new("1", (5000, 5000))), picture(Image.new("1", (20000, 1)))):
        with pytest.raises(ValueError, match="图片"):
            extract_visual(image, "image")


@pytest.mark.parametrize("kind", ("image", "video"))
def test_input_limits_before_decoding(kind):
    with pytest.raises(ValueError, match="10 MiB"):
        extract_visual(bytes(10 * 1024**2 + 1), kind)


@pytest.mark.parametrize("kind", ("image", "video", "unknown"))
def test_diagnostics_never_echo_input(kind):
    for invalid in (b"", b"private-note", b"\x00\x00\x00\x20ftypisomprivate-note"):
        with pytest.raises(ValueError) as err:
            extract_visual(invalid, kind)
        assert "private-note" not in str(err.value)


@pytest.mark.parametrize("fmt", ("mp4", "mov"))
def test_rotated_video_with_real_timestamps_and_no_metadata(fmt):
    note, images = extract_visual(clip(rotation=90, fmt=fmt), "video")
    assert "未读取音轨" in note and "0.00 秒" in note and "1.80 秒" in note
    assert "private-note" not in note
    assert len(images) == 5 and sum(map(len, images)) <= 900 * 1024
    reds = []
    for data in images:
        assert b"private-note" not in data
        with Image.open(BytesIO(data)) as frame:
            assert frame.size == (64, 128) and frame.format == "JPEG"
            reds.append(frame.getpixel((32, 64))[0])
    assert reds == sorted(set(reds))


def test_short_clip_does_not_repeat_the_same_frame():
    _, images = extract_visual(clip(frames=1), "video")
    assert len(images) == 1


def test_zero_io_guard_on_video_decoder(monkeypatch):
    payload = clip()
    open_spy = Mock(wraps=av.open)
    monkeypatch.setattr(av, "open", open_spy)
    for invalid in (b"https://example.invalid/a", b"#EXTM3U\nfile:secret", b"file:///secret"):
        with pytest.raises(ValueError):
            extract_visual(invalid, "video")
    open_spy.assert_not_called()
    extract_visual(payload, "video")
    args, kw = open_spy.call_args
    assert isinstance(args[0], BytesIO)
    assert kw["format"] == "mov"
    assert kw["container_options"]["protocol_whitelist"] == "none"
    assert kw["container_options"]["enable_drefs"] == "0"
    with pytest.raises(ValueError):
        kw["io_open"]("file:ignored", 0, {})


def test_reject_unsupported_codec_duration_and_resolution():
    for payload in [clip(codec="mpeg4"), clip(frames=61, rate=1), clip(frames=1, size=(1936, 64))]:
        with pytest.raises(ValueError, match="视频"):
            extract_visual(payload, "video")


def test_reject_tiff_even_if_submitted_as_a_photo():
    # Only the three documented raster formats should enter the thumbnail path.
    image = picture(Image.new("RGB", (8, 8), "white"), "TIFF")
    with pytest.raises(ValueError, match="图片"):
        extract_visual(image, "image")
