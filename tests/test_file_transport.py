"""Generated file delivery over mocked iLink with fixture files."""

import io
import json
import wave

import av
import httpx
import pytest
from test_ilink import ACCOUNT, OWNER
from test_image_upload import CONFIG, HEADERS, UPLOAD
from test_media_flow import picture
from test_pdf_delivery import pdf_bytes
from test_typing import CONTEXT, RUN
from test_weixin_media import request_handler

from gateway import weixin_upload
from gateway.ilink import ILinkError


def _sample(ext):
    """Short silent audio and blank video with real container headers."""
    if ext == "pdf":
        return pdf_bytes()
    if ext == "png":
        return picture()
    if ext == "txt":
        return "文本成果，不是任务回复".encode()
    data = io.BytesIO()
    if ext == "wav":
        with wave.open(data, "wb") as f:
            f.setparams((1, 2, 16000, 0, "NONE", ""))
            f.writeframes(bytes(16000))
    else:
        with av.open(data, "w", format=ext) as f:
            if ext == "mp3":
                stream = f.add_stream("mp3", rate=44100)
                frame = av.AudioFrame(format="s16", layout="mono", samples=5000)
                frame.sample_rate = 44100
            else:
                stream = f.add_stream("mpeg4", rate=2)
                stream.codec_context.width = stream.codec_context.height = 32
                frame = av.VideoFrame(32, 32, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            for packet in stream.encode(frame):
                f.mux(packet)
            for packet in stream.encode():
                f.mux(packet)
    return data.getvalue()


@pytest.mark.parametrize("ext", ["mp3", "wav", "mp4", "png", "pdf", "txt"])
def test_generated_files_sent_as_encrypted_owner_file_messages(ext):
    raw = _sample(ext)
    name = "我的作品_1." + ext

    async def send(api):
        await api.send_file(ACCOUNT, OWNER, CONTEXT, name, raw, "file", run_id=RUN)

    _, (start, cdn, finish) = request_handler(
        send, CONFIG, httpx.Response(200, headers=HEADERS), {"ret": 0}
    )
    fields = json.loads(start.content)
    assert fields["media_type"] == 3 and fields["rawsize"] == len(raw)
    assert fields["to_user_id"] == OWNER and name.encode() not in start.content
    assert str(cdn.url).split("?")[0] == UPLOAD and cdn.content != raw
    assert {"authorization", "cookie", "ilink-app-id"}.isdisjoint(cdn.headers)
    assert cdn.extensions["timeout"]["write"] > 12
    msg = json.loads(finish.content)["msg"]
    assert msg["to_user_id"] == OWNER and msg["context_token"] == CONTEXT and msg["run_id"] == RUN
    (item,) = msg["item_list"]
    assert item["type"] == 4 and item["file_item"]["file_name"] == name
    assert item["file_item"]["len"] == str(len(raw))


def test_invalid_identity_format_or_size_never_begin_a_file_upload():
    wav = _sample("wav")

    async def run(api):
        for recipient, name, raw in [
            ("other@im.wechat", "example.wav", wav),
            (OWNER, "../example.wav", wav),
            (OWNER, "test.exe", wav),
            (OWNER, "example.wav", b"not an audio file"),
            (OWNER, "example.wav", wav + bytes(20 << 20)),
            (OWNER, "example.txt", b"x" * ((8 << 20) + 1)),
            (OWNER, "example.mp4", wav),
        ]:
            with pytest.raises(ILinkError):
                await api.send_file(ACCOUNT, recipient, CONTEXT, name, raw, "file", run_id=RUN)
        with pytest.raises(ILinkError):
            await api.send_office(ACCOUNT, OWNER, CONTEXT, "example.wav", wav, "office", run_id=RUN)
        with pytest.raises(ValueError):
            weixin_upload.prepare_office(OWNER, "example.wav", wav)

    request_handler(run)
