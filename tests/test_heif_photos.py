"""Offline HEVC stills, including an iPhone-size tiled image through the Linux sandbox."""

import asyncio
import struct
import sys
from io import BytesIO

import pillow_heif
import pytest
from PIL import Image

from gateway.media_pipeline import MediaError, extract
from gateway.visuals import extract_visual


def _photo(size=(128, 64), *, tiled=False, multiple=False):
    image = pillow_heif.from_pillow(Image.new("RGB", size, "red"))
    if multiple:
        image.add_from_pillow(Image.new("RGB", size, "blue"))
    exif = Image.Exif()
    exif[274] = 6
    exif[270] = "private-exif"
    out = BytesIO()
    image.save(
        out,
        save_all=True,
        tile_size=512 if tiled else 0,
        enc_params={"preset": "ultrafast", "x265:pools": "none"},
        exif=exif.tobytes(),
        xmp=b"private-xmp",
        icc_profile=b"private-icc",
    )
    return out.getvalue()


def _check_preview(result, expected_size):
    note, (jpeg,) = result
    assert "JPEG" in note and "private" not in note
    assert len(jpeg) <= 900 * 1024 and b"private-" not in jpeg
    with Image.open(BytesIO(jpeg)) as preview:
        assert preview.size == expected_size and preview.format == "JPEG"
        assert preview.mode == "RGB" and preview.getpixel((5, 5))[0] > 225
        assert not preview.getexif() and not preview.info.get("icc_profile")


@pytest.mark.parametrize("brand", [b"heic", b"mif1"])
def test_static_hevc_brand_and_orientation(brand):
    data = _photo()
    assert all(tag in data for tag in (b"private-exif", b"private-xmp", b"private-icc"))
    _check_preview(extract_visual(data[:8] + brand + data[12:], "image"), (64, 128))


def test_ten_bit_heix_is_converted_to_rgb():
    stream = BytesIO()
    raw = struct.pack("<HHH", 65535, 0, 0) * (128 * 64)
    pillow_heif.from_bytes("RGB;16", (128, 64), raw).save(stream)
    data = stream.getvalue()
    assert data[4:12] == b"ftypheix" and pillow_heif.open_heif(data).info["bit_depth"] == 10
    _check_preview(extract_visual(data, "image"), (128, 64))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_tiled_12mp_photo_in_actual_worker():
    data = _photo((4032, 3024), tiled=True)
    assert data[4:12] == b"ftypheic" and b"grid" in data
    _check_preview(asyncio.run(extract(data, "image")), (1440, 1920))
    with pytest.raises(MediaError, match="图片") as err:
        asyncio.run(extract(data[:32] + b"private-truncated", "image"))
    assert "private" not in str(err.value)


def test_reject_sequences_multiple_images_and_non_hevc_containers():
    data = _photo()
    for payload in (
        _photo(multiple=True),
        data[:8] + b"msf1" + data[12:],
        data[:16] + b"hevc" + data[20:],
        data[:8] + b"avif" + data[12:],
        data.replace(b"heic", b"mif1"),
        data[:8] + b"mp42" + data[12:],
        b"\xff\xff\xff\xff" + data[4:],
    ):
        with pytest.raises(ValueError, match="图片"):
            extract_visual(payload, "image")


@pytest.mark.parametrize("size", [(5000, 5000), (16385, 16)])
def test_reject_excessive_declared_dimensions_before_decode(size, monkeypatch):
    data = bytearray(_photo())
    struct.pack_into(">II", data, data.index(b"ispe") + 8, *size)
    monkeypatch.setattr(pillow_heif.HeifImageFile, "load", lambda self: pytest.fail("decoded pixels"))
    with pytest.raises(ValueError, match="图片"):
        extract_visual(bytes(data), "image")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
@pytest.mark.parametrize("kind", ["image", "detect"])
def test_iphone_24mp_photo_in_actual_worker(kind):
    data = _photo((5712, 4284), tiled=True)
    # An actual 2.4 MB file envelope, padded with a standard ISO BMFF free box.
    padding = 2_400_000 - len(data)
    data += struct.pack(">I4s", padding, b"free") + bytes(padding - 8)
    assert len(data) == 2_400_000
    _check_preview(asyncio.run(extract(data, kind)), (1440, 1920))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_heif_limit_and_decoder_errors_are_distinct_and_private(caplog):
    data = bytearray(_photo())
    struct.pack_into(">II", data, data.index(b"ispe") + 8, 8064, 6048)
    with pytest.raises(MediaError, match="2450 万"):
        asyncio.run(extract(bytes(data), "image"))
    assert "reason=heif_limit" in caplog.text
    caplog.clear()
    with pytest.raises(MediaError, match="主图解码失败"):
        asyncio.run(extract(bytes(data[:32]) + b"private-truncated", "image"))
    assert "reason=heif_decode" in caplog.text
    assert "private" not in caplog.text
