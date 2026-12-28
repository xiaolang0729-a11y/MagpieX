"""Generated documents must be passive and match their claimed format."""

import asyncio
import io

import pytest
from PIL import Image, PngImagePlugin
from test_pdf_delivery import TEXT, pdf_bytes

from gateway.document_output import validate_document
from gateway.office_result import validated


def picture(fmt, **kwargs):
    buf = io.BytesIO()
    Image.new("RGB", (40, 20), "teal").save(buf, fmt, **kwargs)
    return buf.getvalue()


@pytest.mark.parametrize(
    "ext,text",
    [
        ("txt", "\ufeff今天是晴天。\n"),
        ("md", "# 标题\n\n- [x] 完成"),
        ("csv", '\ufeff名称,温度,说明\r\n示例,-1.25,"含有,逗号"\r\n'),
        ("json", '{"项目":[true,42,null]}'),
    ],
)
def test_passive_text(ext, text):
    assert validate_document(text.encode(), ext)
    assert asyncio.run(validated("result." + ext, text.encode()))


@pytest.mark.parametrize(
    "ext,data",
    [
        ("txt", b""),
        ("txt", b"  \n"),
        ("txt", b"x" * (8 * 1024 * 1024 + 1)),
        ("txt", b"%PDF-1.0"),
        ("txt", b"\x7fELF"),
        ("txt", b"abc\x00"),
        ("txt", b"\xff\xfe"),
        ("txt", b"#!/bin/sh"),
        ("txt", b"x" * 32765 + b"api_key=example"),
        ("md", b"<script>alert(1)</script>"),
        ("md", b"![pic](https://example.invalid/item)"),
        ("md", b"[open](https://example.invalid)"),
        ("md", b"[link]: https://example.invalid"),
        ("csv", b'item,price\nbook,"1'),
        ("csv", b"name,count\nbook,1,2"),
        ("csv", b'name,count\nbook,"=2+2"'),
        ("csv", b'name,count\nbook,"\t+SUM(A1:A3)"'),
        ("csv", "姓名,地址\n示例,　＠example".encode()),
        ("csv", b'name,count\nbook,"-1+2"'),
        ("csv", b"name,password\nabc,123"),
        ("json", b'{"broken":}'),
        ("json", b'{"a": NaN}'),
        ("json", b'{"a":1,"a":2}'),
        ("json", rb'{"pass\u0077ord":"example"}'),
        ("js", b"hello"),
        ("exe", b"MZpayload"),
    ],
)
def test_malformed_or_active_text(ext, data):
    with pytest.raises(ValueError):
        validate_document(data, ext)


def test_pdf_text_and_pillow_export():
    assert validate_document(pdf_bytes(), "pdf")
    assert asyncio.run(validated("result.pdf", pdf_bytes()))
    assert validate_document(picture("PDF"), "pdf")


@pytest.mark.parametrize(
    "marker",
    [b"/JS", b"/J#61vaScript", b"/OpenAction", b"/AA", b"/URI", b"/EmbeddedFile", b"/ObjStm", b"/Encrypt"],
)
def test_pdf_rejects_active_names(marker):
    data = pdf_bytes().replace(b"/Type /Catalog", b"/Type /Catalog " + marker, 1)
    with pytest.raises(ValueError):
        validate_document(data, "pdf")


def test_pdf_malformed_or_secret_text():
    doc = pdf_bytes()
    secret = b"api_key=example".ljust(len(TEXT))
    for data in (doc.replace(TEXT.encode(), secret), doc[:-8], doc + b"extra", b"%PDF-not-valid\n%%EOF"):
        with pytest.raises(ValueError):
            validate_document(data, "pdf")


@pytest.mark.parametrize(
    "ext,fmt", [("jpeg", "JPEG"), ("jpg", "JPEG"), ("gif", "GIF"), ("png", "PNG"), ("webp", "WEBP")]
)
def test_constrained_image_formats(ext, fmt):
    data = picture(fmt)
    assert validate_document(data, ext)
    assert asyncio.run(validated("result." + ext, data))
    for candidate in (data + b"trailing", data[:-4], picture("JPEG" if fmt != "JPEG" else "PNG")):
        with pytest.raises(ValueError):
            validate_document(candidate, ext)


def test_gif_frames_and_metadata():
    frame = Image.new("RGB", (40, 20), "orange")
    assert validate_document(picture("GIF", save_all=True, append_images=[frame], loop=0), "gif")
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("comment", "api_key=example")
    with pytest.raises(ValueError):
        validate_document(picture("PNG", pnginfo=metadata), "png")
    with pytest.raises(ValueError):
        validate_document(picture("JPEG", exif=b"Exif\0\0synthetic"), "jpeg")
