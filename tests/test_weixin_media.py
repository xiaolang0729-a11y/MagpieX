"""Owner-only media protocol checks with a memory transport and synthetic packets."""

import asyncio
import base64
import json
import logging
import time

import httpx
import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from test_ilink import ACCOUNT, ITEM, TEXT

from gateway import weixin_media
from gateway.ilink import ILink, ILinkError

KEY = bytes(range(16))
CDN = "https://novac2c.cdn.weixin.qq.com/c2c/download"
PARAM = "ticket+123/hello=="
TOKEN = {"encrypt_query_param": PARAM}
ENCRYPTED = {**TOKEN, "aes_key": base64.b64encode(KEY.hex().encode()).decode()}
IMAGE = {"type": 2, "image_item": {"media": TOKEN}}
VOICE = {"type": 3, "voice_item": {"media": ENCRYPTED}}
SPOKEN = {"type": 3, "voice_item": {"text": "语音识别结果", "media": ENCRYPTED}}
FILE = {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "报价清单.xlsx", "len": "24"}}
VIDEO = {"type": 5, "video_item": {"media": ENCRYPTED, "video_size": 96}}
REF = {"kind": "image", "name": "", "param": PARAM}


def encrypted(data):
    padder = padding.PKCS7(128).padder()
    c = Cipher(algorithms.AES128(KEY), modes.ECB()).encryptor()
    return c.update(padder.update(data) + padder.finalize()) + c.finalize()


def request_handler(action, *responses, media=True):
    requests = []

    def respond(request):
        value = responses[len(requests)]
        requests.append(request)
        if isinstance(value, Exception):
            raise value
        if isinstance(value, httpx.Response):
            return value
        return httpx.Response(200, content=json.dumps(value).encode("ascii"))

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond),
            auth=("other", "identity"),
            params={"default": "private"},
            cookies={"private": "cookie"},
            headers={"Authorization": "Bearer private"},
            follow_redirects=True,
        ) as client:
            return await action(ILink(client, media=media))

    result = asyncio.run(run())
    assert len(requests) == len(responses)
    return result, requests


def poll(*messages, media=True):
    async def action(api):
        cursor, received = await api.poll(ACCOUNT, "")
        assert cursor == "advanced"
        return received

    return request_handler(action, {"msgs": messages, "get_updates_buf": "advanced"}, media=media)[0]


def packet(*items, **fields):
    return {**TEXT, "item_list": list(items), **fields}


def test_media_preserves_caption_order_and_original_names():
    received = poll(packet(IMAGE, ITEM, VIDEO, FILE, VOICE))
    assert len(received) == 1
    msg = received[0]
    assert msg["text"] == ITEM["text_item"]["text"]
    assert msg["id"] == str(TEXT["message_id"]) and msg["context"] == TEXT["context_token"]
    assert msg["attachments"] == [
        REF,
        {**REF, "kind": "video", "key": KEY.hex()},
        {**REF, "kind": "file", "name": "报价清单.xlsx", "key": KEY.hex()},
        {**REF, "kind": "voice", "key": KEY.hex()},
    ]
    assert json.loads(json.dumps(msg)) == msg
    assert poll(packet(IMAGE), packet(VOICE), packet(ITEM, FILE), packet(SPOKEN), media=False) == []


def test_voice_transcription_is_an_instruction_without_cdn_data():
    single, paired = poll(packet(SPOKEN), packet(IMAGE, SPOKEN))
    assert single["text"] == "语音识别结果"
    assert "attachments" not in single and PARAM not in json.dumps(single)
    assert paired["text"] == single["text"] and paired["attachments"] == [REF]
    assert poll(packet(VOICE))[0]["text"] == ""


def test_media_envelope_rejects_untrusted_origins_quotes_incomplete_and_stale():
    stale = int(time.time() * 1000) - 650_000
    for overrides in (
        {"from_user_id": "other@im.wechat"},
        {"to_user_id": "other@im.bot"},
        {"message_type": 2},
        {"group_id": "group"},
        {"room_id": "group"},
        {"chatroom_id": "group"},
        {"is_group": True},
        {"delete_time_ms": 1},
        {"message_state": 1},
        {"context_token": ""},
        {"context_token": "\ud800"},
        {"create_time_ms": stale},
        {"ref_msg": {}},
        {"message_id": 0},
        {"message_id": None},
    ):
        assert not poll(packet(ITEM, IMAGE, **overrides))
    for change in (
        {"ref_msg": {"message_item": IMAGE}},
        {"is_completed": False},
        {"create_time_ms": stale},
        {"create_time_ms": "invalid"},
    ):
        assert not poll(packet(ITEM, {**IMAGE, **change}, create_time_ms=stale + 650_000))
    assert not poll(packet(ITEM, IMAGE, None))
    result = poll(packet(ITEM, {**IMAGE, "msg_id": "302"}, message_id=None))
    assert result[0]["id"] == "302"


@pytest.mark.parametrize(
    "item",
    [
        {"type": 2, "image_item": {"thumb_media": ENCRYPTED}},
        {"type": 2, "image_item": {"media": None}},
        {"type": 2, "image_item": {"media": TOKEN, "aeskey": "short"}},
        {"type": 2, "image_item": {"media": {**TOKEN, "aes_key": "bad"}}},
        {"type": 2, "image_item": {"media": {"encrypt_query_param": "\ud800"}}},
        {"type": 2, "image_item": {"media": {"encrypt_query_param": "a" * 8193}}},
        {"type": 3, "voice_item": {"text": "\ud800"}},
        {"type": 3, "voice_item": {"text": 5}},
        {"type": 4, "file_item": {"media": TOKEN}},
        {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "../x"}},
        {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "foo\\f"}},
        {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "\u202eexe.txt"}},
        {"type": 4, "file_item": {"media": ENCRYPTED, "file_name": "\ud800"}},
        {"type": 4, "file_item": {"media": ENCRYPTED, "len": "10485761"}},
        {"type": 5, "video_item": {"media": ENCRYPTED, "video_size": 10485761}},
        {"type": 5, "video_item": {"media": ENCRYPTED, "video_size": "not-a-number"}},
        {"type": 5, "video_item": {}},
        {"type": 5, "video_item": {"media": {**TOKEN, "aes_key": base64.b64encode(b"z" * 32).decode()}}},
        {"type": 9},
        {"type": []},
        SPOKEN,
    ],
)
def test_malformed_attachment_blocks_the_whole_turn(item):
    msg = poll(packet(ITEM, FILE, item))[0]
    assert msg["media_error"] and msg["text"] == ""
    assert "attachments" not in msg and KEY.hex() not in json.dumps(msg)


def test_limit_never_silently_truncates():
    msg = poll(packet(*([IMAGE] * (weixin_media.MAX_ATTACHMENTS + 1))))[0]
    assert msg["media_error"] and "attachments" not in msg


@pytest.mark.parametrize(
    "url",
    [
        "http://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=secret",
        "https://notnovac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=secret",
        "https://novac2c.cdn.weixin.qq.com.evil.test/c2c/download?encrypted_query_param=secret",
        "https://novac2c.cdn.weixin.qq.com@evil.test/c2c/download?encrypted_query_param=secret",
        "https://novac2c.cdn.weixin.qq.com:443/c2c/download?encrypted_query_param=secret",
        CDN + "/../download?encrypted_query_param=secret",
        CDN + "?encrypted_query_param=%0d%0a",
        CDN + "?encrypted_query_param=%ZZ",
        CDN + "?encrypted_query_param=x#frag",
        CDN + "?encrypted_query_param=x&another=1",
        CDN + "?encrypted_query_param=",
    ],
)
def test_reject_untrusted_or_ambiguous_full_urls(url):
    item = {"type": 2, "image_item": {"media": {"full_url": url}}}
    msg = poll(packet(item))[0]
    assert "media_error" in msg and "attachments" not in msg


@pytest.mark.parametrize(
    "item",
    [
        {"type": 2, "image_item": {"media": {**TOKEN, "aes_key": base64.b64encode(KEY).decode()}}},
        {"type": 2, "image_item": {"media": {**TOKEN, "aes_key": "bogus"}, "aeskey": KEY.hex().upper()}},
        {
            "type": 2,
            "image_item": {
                "media": {"full_url": CDN + "?encrypted_query_param=ticket%2B123%2Fhello%3D%3D"},
                "aeskey": KEY.hex(),
            },
        },
        FILE,
        VOICE,
        VIDEO,
    ],
)
def test_download_decrypt_and_no_sensitive_request_inheritance(item, caplog):
    caplog.set_level(logging.INFO, logger="httpx")
    raw = b"sample payload." * 3

    async def action(api):
        _, messages = await api.poll(ACCOUNT, "")
        return await api.download_media(messages[0]["attachments"][0], len(raw))

    result, (_, fetch) = request_handler(
        action, {"msgs": [packet(item)]}, httpx.Response(200, content=encrypted(raw))
    )
    assert result == raw
    assert fetch.method == "GET"
    assert str(fetch.url) == CDN + "?encrypted_query_param=ticket%2B123%2Fhello%3D%3D"
    assert fetch.headers["accept-encoding"] == "identity"
    assert not set(fetch.headers).intersection(
        {"cookie", "authorization", "authorizationtype", "x-wechat-uin", "ilink-app-id"}
    )
    assert "ticket" not in caplog.text and KEY.hex() not in caplog.text


def test_image_plain_without_key_and_fixed_destination_after_storage():
    ref = {**REF, "param": "https://elsewhere.invalid/secret#x&k=v"}

    async def action(api):
        return await api.download_media(ref, 8)

    result, (fetch,) = request_handler(action, httpx.Response(200, content=b"jpg-data"))
    assert result == b"jpg-data"
    assert fetch.url.host == "novac2c.cdn.weixin.qq.com"
    assert dict(fetch.url.params) == {"encrypted_query_param": ref["param"]}


@pytest.mark.parametrize(
    "ref,limit",
    [
        (REF, 0),
        (REF, -1),
        (REF, True),
        ({}, 8),
        ({**REF, "kind": "file"}, 8),
        ({**REF, "key": "wrong"}, 8),
        ({**REF, "param": ""}, 8),
    ],
)
def test_invalid_private_reference_fails_before_network(ref, limit):
    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(ref, limit)

    request_handler(action)


def test_media_opt_in_is_required_even_for_a_valid_reference():
    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(REF, 1024)

    request_handler(action, media=False)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(302, headers={"Location": "https://evil.invalid/ticket"}),
        httpx.Response(401),
        httpx.Response(404),
        httpx.Response(206, content=b"partial"),
        httpx.Response(200, content=b"short", headers={"Content-Length": "18"}),
        httpx.Response(200, content=b"x" * 17),
        httpx.Response(200, content=b""),
        httpx.Response(200, content=encrypted(b"x" * 9)),
        httpx.Response(200, content=encrypted(b"")),
        httpx.Response(200, content=encrypted(b"test")[:-1]),
        httpx.ReadTimeout("secret-ticket"),
        httpx.RemoteProtocolError("secret-ticket"),
    ],
)
def test_download_blocks_redirects_invalid_padding_and_bad_lengths(response):
    async def action(api):
        with pytest.raises(ILinkError, match="^Media unavailable$"):
            await api.download_media({**REF, "key": KEY.hex()}, 8)

    request_handler(action, response)


class Chunks(httpx.AsyncByteStream):
    def __init__(self, chunks, slow=False):
        self.chunks = chunks
        self.slow = slow
        self.closed = False
        self.read = 0

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.slow:
                await asyncio.sleep(1)
            self.read += 1
            yield chunk

    async def aclose(self):
        self.closed = True


def test_stream_limit_without_content_length_stops_early():
    stream = Chunks([b"a" * 7, b"bc", b"must not read"])

    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(REF, 8)

    request_handler(action, httpx.Response(200, stream=stream))
    assert stream.closed and stream.read == 2


def test_total_timeout_closes_response(monkeypatch):
    monkeypatch.setattr(weixin_media, "_TIMEOUT", 0.01)
    stream = Chunks([b"a"], slow=True)

    async def action(api):
        with pytest.raises(ILinkError):
            await api.download_media(REF, 8)

    request_handler(action, httpx.Response(200, stream=stream))
    assert stream.closed


def test_no_response_body_read_for_encoding_or_oversize():
    for headers in ({"Content-Encoding": "gzip"}, {"Content-Length": str(weixin_media.MAX_BYTES + 1)}):
        stream = Chunks([b"unsafe"])

        async def action(api):
            with pytest.raises(ILinkError):
                await api.download_media(REF, 2 * weixin_media.MAX_BYTES)

        request_handler(action, httpx.Response(200, stream=stream, headers=headers))
        assert stream.closed and stream.read == 0


def test_decrypt_across_chunk_boundaries():
    payload = b"block-data-consistent" * 70
    data = encrypted(payload)
    stream = Chunks([data[i : i + 5] for i in range(0, len(data), 5)])

    async def action(api):
        return await api.download_media({**REF, "key": KEY.hex()}, len(payload))

    result, _ = request_handler(action, httpx.Response(200, stream=stream))
    assert result == payload and stream.closed


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"text": ""},
        {"text": "   "},
        {"media": {}},
        {"media": TOKEN},
        {"media": {"aes_key": ENCRYPTED["aes_key"]}},
        {"media": {"full_url": "https://wrong.example/private"}},
    ],
)
def test_voice_without_transcript_or_usable_cdn_reports_actionable_notice(body):
    item = {"type": 3, "voice_item": body}
    msg = poll(packet(item))[0]
    assert msg["text"] == "" and msg["id"] == str(TEXT["message_id"])
    assert "转成文字" in msg["media_error"] and "attachments" not in msg
    with_caption = poll(packet(item, ITEM))[0]
    assert with_caption == msg


@pytest.mark.parametrize(
    "items",
    [
        [ITEM, IMAGE],
        [IMAGE, ITEM],
        [IMAGE, {"type": 3, "voice_item": {"text": ITEM["text_item"]["text"]}}],
    ],
)
def test_envelope_id_is_sufficient_for_media_and_caption_or_transcript_in_any_order(items):
    msg = poll(packet(*items))[0]
    assert msg == {
        "id": str(TEXT["message_id"]),
        "context": TEXT["context_token"],
        "sender": ACCOUNT["user_id"],
        "text": ITEM["text_item"]["text"],
        "attachments": [REF],
    }


def test_voice_without_cdn_can_still_use_an_existing_transcript():
    voice = {"type": 3, "voice_item": {"text": "查一下库存", "encode_type": 6, "playtime": 1320}}
    msg = poll(packet(voice))[0]
    assert msg["id"] == str(TEXT["message_id"]) and msg["text"] == "查一下库存"
    assert "attachments" not in msg and "media_error" not in msg
