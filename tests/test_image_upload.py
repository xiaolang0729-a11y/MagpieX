"""Native image replies, synthetic JPEG and offline transport only."""

import asyncio
import base64
import hashlib
import io
import json
import logging
import re

import httpx
import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image
from test_ilink import ACCOUNT, BASE, OWNER
from test_typing import BASE_INFO, CONTEXT, RUN
from test_weixin_media import Chunks, request_handler

from gateway import weixin_upload
from gateway.ilink import ILink, ILinkError, SessionExpired

UPLOAD = "https://novac2c.cdn.weixin.qq.com/c2c/upload"
PARAM = "mock-upload-ticket+123/hello=="
CONFIG = {"upload_param": PARAM}
TICKET = "mock-download-ticket/=="
HEADERS = {"x-encrypted-param": TICKET}


def picture():
    buf = io.BytesIO()
    Image.new("RGB", (16, 12), "orange").save(buf, "JPEG")
    return buf.getvalue()


async def send(api, **extra):
    args = {
        "account": ACCOUNT,
        "sender": OWNER,
        "context": CONTEXT,
        "client_id": "image-id",
        "jpeg": picture(),
        "run_id": RUN,
    }
    await api.send_image(**{**args, **extra})


@pytest.mark.parametrize("full", [True, False])
def test_native_image_wire_and_private_fields(full, caplog):
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpcore.http11").debug("receive_response_headers.complete %r", HEADERS)
    full_url = UPLOAD + "?encrypted_query_param=opaque%2Bsignature%3D&version=1"
    config = {**CONFIG, "upload_full_url": full_url} if full else CONFIG
    stream = Chunks([b"must not read"])
    _, (initialize, upload, finish) = request_handler(
        send, config, httpx.Response(200, headers=HEADERS, stream=stream), {"ret": 0}
    )
    assert stream.closed and not stream.read
    assert str(initialize.url) == BASE + "/ilink/bot/getuploadurl"
    assert str(finish.url) == BASE + "/ilink/bot/sendmessage"
    for req in (initialize, finish):
        assert req.method == "POST" and req.headers["Authorization"] == "Bearer test-token"
        assert req.headers["AuthorizationType"] == "ilink_bot_token"
    jpeg = picture()
    fields = json.loads(initialize.content)
    key = fields["aeskey"]
    assert re.fullmatch("[a-f0-9]{32}", key)
    assert re.fullmatch("[a-f0-9]{32}", fields["filekey"])
    assert key != fields["filekey"]
    assert fields == {
        "filekey": fields["filekey"],
        "media_type": 1,
        "to_user_id": OWNER,
        "rawsize": len(jpeg),
        "rawfilemd5": hashlib.md5(jpeg, usedforsecurity=False).hexdigest(),
        "filesize": 16 * (1 + len(jpeg) // 16),
        "no_need_thumb": True,
        "aeskey": key,
        "base_info": BASE_INFO,
    }
    assert upload.method == "POST" and upload.headers["Content-Type"] == "application/octet-stream"
    assert set(upload.headers).isdisjoint(
        {"cookie", "authorization", "authorizationtype", "x-wechat-uin", "ilink-app-id"}
    )
    if full:
        assert str(upload.url) == full_url
    else:
        assert str(upload.url).split("?")[0] == UPLOAD
        assert dict(upload.url.params) == {"encrypted_query_param": PARAM, "filekey": fields["filekey"]}
    assert len(upload.content) == fields["filesize"]
    cipher = Cipher(algorithms.AES128(bytes.fromhex(key)), modes.ECB()).decryptor()
    unpad = padding.PKCS7(128).unpadder()
    assert unpad.update(cipher.update(upload.content) + cipher.finalize()) + unpad.finalize() == jpeg
    encoded = base64.b64encode(key.encode()).decode()
    assert json.loads(finish.content) == {
        "msg": {
            "from_user_id": "",
            "to_user_id": OWNER,
            "client_id": "image-id",
            "context_token": CONTEXT,
            "message_type": 2,
            "message_state": 2,
            "run_id": RUN,
            "item_list": [
                {
                    "type": 2,
                    "image_item": {
                        "media": {"encrypt_query_param": TICKET, "aes_key": encoded, "encrypt_type": 1},
                        "mid_size": len(upload.content),
                    },
                }
            ],
        },
        "base_info": BASE_INFO,
    }
    for value in (OWNER, "test-token", PARAM, UPLOAD, TICKET, key, encoded, fields["filekey"], CONTEXT):
        assert value not in caplog.text


def test_no_upload_until_valid_owner_context_run_and_jpeg():
    async def invalid(api):
        for bad in (
            {"sender": "other@im.wechat"},
            {"account": {**ACCOUNT, "user_id": "group@chatroom"}},
            {"account": {**ACCOUNT, "bot_id": OWNER}},
            {"account": {**ACCOUNT, "token": ""}},
            {"account": {**ACCOUNT, "base_url": "https://wrong.invalid"}},
            {"context": ""},
            {"client_id": " "},
            {"run_id": None},
            {"run_id": RUN.upper()},
            {"jpeg": "/path/test.jpg"},
            {"jpeg": b"not a jpeg"},
            {"jpeg": picture()[:-2]},
            {"jpeg": b"\xff\xd8\xff" + bytes(900 * 1024) + b"\xff\xd9"},
        ):
            with pytest.raises(ILinkError):
                await send(api, **bad)

    async def disabled(api):
        with pytest.raises(ILinkError, match="disabled"):
            await send(api)

    request_handler(invalid)
    request_handler(disabled, media=False)
    assert weixin_upload.MAX_JPEG == 900 * 1024


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"upload_param": "x\nbad"},
        {"upload_param": "x" * 8193},
        {"upload_param": []},
        *[
            {**CONFIG, "upload_full_url": url}
            for url in (
                "https://evil.invalid/c2c/upload?secret",
                UPLOAD.replace("https:", "http:") + "?x",
                UPLOAD.replace(".qq.com", ".qq.com.evil.invalid") + "?x",
                UPLOAD.replace(".qq.com", ".qq.com:8080") + "?x",
                UPLOAD + "/../other?x",
                UPLOAD + "?x#fragment",
                UPLOAD + "?x%zz",
                UPLOAD + "?x\ny",
                UPLOAD,
                [],
                UPLOAD + "?" + "s" * 25000,
            )
        ],
    ],
)
def test_refuse_invalid_upload_descriptor_without_fetching(config):
    async def invalid(api):
        with pytest.raises(ILinkError):
            await send(api)

    request_handler(invalid, config)


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(302, headers={"Location": "https://wrong.invalid/" + TICKET}),
        httpx.Response(401),
        httpx.Response(500),
        httpx.Response(200),
        httpx.Response(201, headers=HEADERS),
        httpx.Response(200, headers=[("x-encrypted-param", TICKET)] * 2),
        httpx.Response(200, headers={"x-encrypted-param": "a" * 8193}),
        httpx.ReadTimeout(TICKET),
    ],
)
def test_cdn_failure_is_local_not_auth_expiry_and_never_retried(failure):
    async def invalid(api):
        with pytest.raises(ILinkError) as err:
            await send(api)
        assert not isinstance(err.value, SessionExpired) and TICKET not in str(err.value)

    request_handler(invalid, CONFIG, failure)


@pytest.mark.parametrize("final", [True, False])
@pytest.mark.parametrize(
    "failure,exc",
    [
        (401, SessionExpired),
        ({"ret": -14}, SessionExpired),
        ({"ret": 4, "errmsg": TICKET}, ILinkError),
        (307, ILinkError),
        (500, ILinkError),
        (204, ILinkError),
        (httpx.ReadTimeout(TICKET), ILinkError),
    ],
)
def test_ilink_failure_and_ambiguous_send_are_never_replayed(final, failure, exc):
    async def invalid(api):
        with pytest.raises(exc) as err:
            await send(api)
        assert TICKET not in str(err.value)

    if isinstance(failure, int):
        failure = httpx.Response(failure, headers={"Location": "https://wrong.invalid/" + TICKET})
    before = [CONFIG, httpx.Response(200, headers=HEADERS)] if final else []
    request_handler(invalid, *before, failure)


def test_limits_acknowledgment_size_and_total_wall_time(monkeypatch):
    async def invalid(api):
        with pytest.raises(ILinkError):
            await send(api)

    stream = Chunks([b"x" * 65537, b"never read"])
    request_handler(invalid, httpx.Response(200, stream=stream))
    assert stream.closed and stream.read == 1
    monkeypatch.setattr("gateway.ilink._IMAGE_TIMEOUT", 0.01)
    slow = Chunks([b"{}"], slow=True)
    request_handler(invalid, httpx.Response(200, stream=slow))
    assert slow.closed and not slow.read


def test_image_send_propagates_external_cancellation():
    async def scenario():
        started = asyncio.Event()

        async def serve(request):
            started.set()
            await asyncio.Event().wait()

        async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
            job = asyncio.create_task(send(ILink(client, media=True)))
            await started.wait()
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job

    asyncio.run(scenario())
