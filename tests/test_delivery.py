"""Offline MCP Events transport tests. No real callback is contacted."""

import asyncio
import base64
import json
import socket
from contextlib import asynccontextmanager

import aiohttp
import pytest
from standardwebhooks.webhooks import Webhook

from gateway.delivery import Delivery, DeliveryError, _PublicResolver

HOST = "events.example.org"
URL = f"https://{HOST}/a%2Fb?q=%3A"
SECRET = "whsec_" + base64.b64encode(bytes(range(32))).decode()
OLD = "whsec_" + base64.b64encode(bytes(range(24))).decode()
SUB = "sub_1"
EVENT = {
    "eventId": "evt_1",
    "name": "message.created",
    "timestamp": "2026-10-01T12:05:00Z",
    "data": {"text": "你好"},
    "cursor": None,
}


@pytest.fixture
def delivery(monkeypatch):
    async def no_network(*args, **kwargs):
        pytest.fail("No actual HTTP request allowed")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", no_network)
    return Delivery((HOST, "*.allowed.test"))


def _stub(monkeypatch, code=200, reply=None, expected_sub=SUB):
    calls = []

    @asynccontextmanager
    async def post(client, target, *, data, headers, allow_redirects):
        assert str(target) == URL and not allow_redirects
        assert not client.trust_env and not client.connector.use_dns_cache
        assert isinstance(client.connector._resolver, _PublicResolver)
        assert client.connector._ssl is True
        body = Webhook(SECRET).verify(data, headers)
        assert headers["Content-Type"] == "application/json"
        if expected_sub is not None:
            assert headers["X-MCP-Subscription-Id"] == expected_sub
        calls.append((body, headers, data))

        class Response:
            status = code

            @property
            def content(self):
                return self

            async def iter_chunked(self, size):
                content = (
                    reply if reply is not None else json.dumps({"challenge": body["challenge"]}).encode()
                )
                for i in range(0, len(content), 7):
                    yield content[i : i + 7]

        yield Response()

    monkeypatch.setattr(aiohttp.ClientSession, "post", post)
    return calls


def test_signed_unique_challenge(delivery, monkeypatch):
    calls = _stub(monkeypatch)
    for _ in range(2):
        asyncio.run(delivery.verify(URL, SECRET, SUB))
    a, b = calls
    assert a[0]["type"] == "verification" and set(a[0]) == {"type", "challenge"}
    assert a[0]["challenge"] and a[0]["challenge"] != b[0]["challenge"]
    assert a[1]["webhook-id"] != b[1]["webhook-id"]


@pytest.mark.parametrize(
    "reply", [b"{}", b"[]", b"invalid", b" " * 4097, b'{"challenge":"bad"}', b'{"challenge":4}']
)
def test_challenge_must_match(delivery, monkeypatch, reply):
    _stub(monkeypatch, reply=reply)
    with pytest.raises(DeliveryError, match="challenge_failed"):
        asyncio.run(delivery.verify(URL, SECRET, SUB))


def test_signed_unicode_event_and_rotation(delivery, monkeypatch):
    calls = _stub(monkeypatch, 204)
    asyncio.run(delivery.send(URL, SECRET, SUB, EVENT, previous_secret=OLD))
    body, headers, data = calls[0]
    assert body == EVENT and headers["webhook-id"] == body["eventId"]
    assert "你好".encode() in data and Webhook(OLD).verify(data, headers) == EVENT
    assert SECRET not in str(headers) and OLD not in str(headers)


@pytest.mark.parametrize(
    "code,retryable",
    [(302, False), (307, False), (400, False), (410, False), (413, False), (429, True), (503, True)],
)
def test_status_and_redirects(delivery, monkeypatch, code, retryable):
    calls = _stub(monkeypatch, code)
    with pytest.raises(DeliveryError) as caught:
        asyncio.run(delivery.send(URL, SECRET, SUB, EVENT))
    assert caught.value.status == code and caught.value.retryable is retryable
    assert len(calls) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://events.example.org",
        "https://evil.test",
        "https://events.example.org:8443",
        "https://@events.example.org",
        "https://name:pass@events.example.org",
        "https://events.example.org@evil.test",
        "https://events.example.org#",
        "https://allowed.test",
        "https://unallowed.test",
        "https://a.allowed.test.evil.org",
        "https://events.example.org\\@bad.test",
        "https://events.example.org\n",
        "https://127.0.0.1",
        "https://[::1]",
        "https://2130706433",
        "https://127.1",
    ],
)
def test_invalid_urls(delivery, url):
    with pytest.raises(DeliveryError):
        delivery.validate(url, SECRET)


def test_wildcard_label_boundary(delivery):
    delivery.validate("https://A.b.allowed.test/a", SECRET)
    with pytest.raises(DeliveryError):
        Delivery(()).validate(URL, SECRET)


@pytest.mark.parametrize(
    "secret", ["", "not-a-secret", "whsec_!!!!", SECRET + "!", "whsec_" + "Y" * 28, "whsec_" + "Y" * 88]
)
def test_invalid_secret(delivery, secret):
    with pytest.raises(DeliveryError, match="invalid_secret"):
        delivery.validate(URL, secret)


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"eventId": "bad\r\nid"},
        {"type": "verification"},
        {"eventId": "1", "data": float("nan")},
        {"eventId": "1", "data": "一" * 90000},
    ],
)
def test_bad_event_is_not_posted(delivery, event):
    with pytest.raises(DeliveryError):
        asyncio.run(delivery.send(URL, SECRET, SUB, event))


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "127.0.0.1",
        "10.0.0.1",
        "100.64.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.0.0.9",
        "192.168.1.1",
        "192.88.99.2",
        "198.18.0.1",
        "203.0.113.2",
        "224.0.0.1",
        "::1",
        "::ffff:127.0.0.1",
        "64:ff9b::a00:1",
        "fc00::1",
        "fe80::1",
        "2001:db8::1",
        "2002:7f00:1::1",
        "3fff::1",
        "ff00::1",
    ],
)
def test_dns_checked_on_every_resolution(monkeypatch, address):
    async def check():
        answers = iter([["8.8.8.8", "2606:4700:4700::1111"], ["8.8.8.8", address]])

        async def lookup(host, port, **kwargs):
            assert host == HOST and port == 443
            return [
                (
                    socket.AF_INET6 if ":" in ip else socket.AF_INET,
                    socket.SOCK_STREAM,
                    6,
                    "",
                    (ip, port, 0, 0) if ":" in ip else (ip, port),
                )
                for ip in next(answers)
            ]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        resolver = _PublicResolver()
        records = await resolver.resolve(HOST, 443)
        assert [r["host"] for r in records] == ["8.8.8.8", "2606:4700:4700::1111"]
        with pytest.raises(DeliveryError, match="blocked_address"):
            await resolver.resolve(HOST, 443)

    asyncio.run(check())


def test_error_redaction(delivery, monkeypatch):
    async def failure(*args, **kwargs):
        raise TimeoutError(f"{URL} {SECRET}")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", failure)
    with pytest.raises(DeliveryError) as caught:
        asyncio.run(delivery.verify(URL, SECRET, SUB))
    assert str(caught.value) == caught.value.reason == "timeout"
    assert caught.value.retryable and caught.value.__suppress_context__


def test_connector_dials_validated_ip_with_original_tls_name(monkeypatch):
    """Exercise the real connector through resolution, but never open a socket."""

    async def run():
        answers = iter(["8.8.8.8", "127.0.0.1"])
        attempts = []

        async def lookup(host, port, **kwargs):
            assert (host, port) == (HOST, 443)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), 443))]

        async def fake_dial(self, *args, addr_infos, ssl, server_hostname, **kwargs):
            assert ssl.check_hostname and server_hostname == HOST
            attempts.append(addr_infos[0][4])
            raise TimeoutError()

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
        monkeypatch.setattr(aiohttp.TCPConnector, "_wrap_create_connection", fake_dial)
        client = Delivery((HOST,))
        with pytest.raises(DeliveryError, match="timeout"):
            await client.verify(URL, SECRET, SUB)
        with pytest.raises(DeliveryError, match="blocked_address"):
            await client.send(URL, SECRET, SUB, EVENT)
        assert attempts == [("8.8.8.8", 443)]

    asyncio.run(run())
