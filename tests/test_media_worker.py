"""Exercise the deployed parser protocol and resource boundary with offline inputs."""

import asyncio
import json
import os
import subprocess
import sys
from io import BytesIO

import pytest
from PIL import Image
from test_visuals import clip, picture

from gateway.media_pipeline import WORKER, MediaError, extract

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")


def test_actual_worker_reencodes_large_picture_and_removes_exif():
    image = Image.effect_noise((2200, 1700), 90)
    exif = Image.Exif()
    exif[270] = "private-field"
    payload = picture(image, exif=exif.tobytes())
    text, (jpeg,) = asyncio.run(extract(payload, "image"))
    assert "JPEG" in text and len(jpeg) <= 900 * 1024 and b"private-field" not in jpeg
    with Image.open(BytesIO(jpeg)) as preview:
        assert preview.format == "JPEG" and max(preview.size) <= 1920
        preview.verify()


def test_actual_worker_video_only_samples_images():
    text, images = asyncio.run(extract(clip(rotation=90), "video"))
    assert "未读取音轨" in text and "0.00 秒" in text
    assert len(images) == 5 and sum(map(len, images)) <= 900 * 1024
    for frame in images:
        with Image.open(BytesIO(frame)) as decoded:
            assert decoded.size == (64, 128)
            decoded.verify()


def test_actual_worker_scanned_pdf_and_csv():
    pdf = picture(Image.new("RGB", (500, 700), "blue"), "PDF")
    text, (jpeg,) = asyncio.run(extract(pdf, ".pdf"))
    assert "预览图" in text and jpeg.startswith(b"\xff\xd8")
    text, images = asyncio.run(extract('商品,金额\r\n"笔,蓝色",100'.encode(), ".csv"))
    assert "笔,蓝色\t100" in text and not images


@pytest.mark.parametrize("kind", ["image", "video", ".pdf", ".xlsx", ".docx", ".exe"])
def test_real_decoding_failures_do_not_expose_data(kind):
    with pytest.raises(MediaError) as exc:
        asyncio.run(extract(b"invalid-private-payload", kind))
    assert "private" not in str(exc.value)


def test_seccomp_and_resource_limits_are_active_inside_decoder():
    # Replace only the decoder in an isolated interpreter. No real network request is attempted.
    probe = """
import errno, os, resource, runpy, socket, sys, types
worker = runpy.run_path(sys.argv[1])
def inspect_boundary(payload, kind):
    assert payload == b"test" and kind == "image"
    assert "ADMIN_KEY" not in os.environ
    assert resource.getrlimit(resource.RLIMIT_AS)[1] <= 300 << 20
    assert resource.getrlimit(resource.RLIMIT_NOFILE)[1] <= 48
    assert resource.getrlimit(resource.RLIMIT_CPU)[1] <= 20
    assert resource.getrlimit(resource.RLIMIT_FSIZE)[1] == 0
    for family in (socket.AF_INET, socket.AF_INET6, socket.AF_UNIX):
        try:
            socket.socket(family).close()
        except PermissionError as exc:
            assert exc.errno == errno.EPERM
        else:
            raise AssertionError("socket was permitted")
    return "isolated", []
sys.modules["gateway.visuals"] = types.SimpleNamespace(extract_visual=inspect_boundary)
sys.argv[:] = ["worker", "image"]
worker["main"]()
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(WORKER)],
        env={"LANG": "C.UTF-8", "PATH": os.defpath, "HOME": "/nonexistent"},
        cwd="/",
        input=b"test",
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert json.loads(result.stdout) == {"text": "isolated", "images": []}
