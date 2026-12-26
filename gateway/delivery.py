"""Outbound MCP Events transport. The caller manages subscriptions and retries."""

import asyncio
import base64
import ipaddress
import json
import re
import secrets
import socket
from datetime import UTC, datetime

import aiohttp
from aiohttp.resolver import ThreadedResolver
from standardwebhooks.webhooks import Webhook
from yarl import URL


class DeliveryError(Exception):
    """Only non-sensitive categories and numeric status codes leave this module."""

    def __init__(self, reason: str, status: int | None = None, *, retryable: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.retryable = retryable


# Also exclude special-use ranges not consistently flagged by Python 3.12.
_V4_EXCLUSIONS = tuple(
    map(
        ipaddress.ip_network,
        (
            "192.0.0.0/24",
            "192.88.99.0/24",
            "224.0.0.0/4",
        ),
    )
)
_V6_UNICAST = ipaddress.ip_network("2000::/3")
_V6_EXCLUSIONS = tuple(
    map(
        ipaddress.ip_network,
        (
            "2001::/23",
            "2001:db8::/32",
            "2002::/16",
            "3fff::/20",
        ),
    )
)


def _public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if not ip.is_global or "%" in address:
        return False
    if ip.version == 4:
        return not any(ip in network for network in _V4_EXCLUSIONS)
    return ip in _V6_UNICAST and not any(ip in network for network in _V6_EXCLUSIONS)


class _PublicResolver(ThreadedResolver):
    async def resolve(self, host: str, port: int = 0, family=socket.AF_UNSPEC):
        # The connector dials these numeric records directly, without looking up
        # the hostname again. The original URL still supplies the TLS hostname.
        records = await super().resolve(host, port, family)
        if not records:
            raise DeliveryError("dns_failed", retryable=True)
        if not all(_public(record["host"]) for record in records):
            raise DeliveryError("blocked_address")
        return records


def _key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith("whsec_") or len(secret) > 94:
        raise DeliveryError("invalid_secret")
    encoded = secret[6:]
    try:
        key = base64.b64decode(
            encoded if "=" in encoded else encoded + "=" * (-len(encoded) % 4), validate=True
        )
    except ValueError:
        raise DeliveryError("invalid_secret") from None
    if not 24 <= len(key) <= 64:
        raise DeliveryError("invalid_secret")
    return key


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[!-~]{1,256}", value):
        raise DeliveryError("invalid_id")
    return value


async def _check_echo(response, challenge: str) -> None:
    buf = bytearray()
    async for chunk in response.content.iter_chunked(4096):
        buf.extend(chunk)
        if len(buf) > 4096:
            raise DeliveryError("challenge_failed")
    try:
        result = json.loads(buf)
    except (ValueError, RecursionError):
        raise DeliveryError("challenge_failed") from None
    echo = result.get("challenge") if isinstance(result, dict) else None
    if not isinstance(echo, str) or not echo.isascii() or not secrets.compare_digest(echo, challenge):
        raise DeliveryError("challenge_failed")


class Delivery:
    """HTTPS callbacks on port 443 to explicitly allowed DNS names only."""

    def __init__(self, allowed_hosts: tuple[str, ...]):
        self._hosts = tuple(rule.strip().lower() for rule in allowed_hosts)

    def _target(self, url: str) -> URL:
        if not isinstance(url, str) or not re.fullmatch(r"[!-~]{1,8192}", url) or "#" in url or "\\" in url:
            raise DeliveryError("invalid_url")
        try:
            # Keep opaque path and query bytes intact, including escaped slashes.
            target = URL(url, encoded=True)
            host = (target.raw_host or "").lower()
            authority = target.raw_authority.lower()
        except (ValueError, UnicodeError):
            raise DeliveryError("invalid_url") from None
        # Numeric addresses bypass aiohttp's resolver, so don't allow IP literals.
        if (
            target.scheme != "https"
            or authority not in (host, host + ":443")
            or len(host) > 253
            or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host)
            or host.endswith((".localhost", ".local", ".internal"))
        ):
            raise DeliveryError("invalid_url")
        for rule in self._hosts:
            if rule == host or (rule.startswith("*.") and "." in rule[2:] and host.endswith(rule[1:])):
                return target
        raise DeliveryError("host_not_allowed")

    def validate(self, url: str, secret: str) -> None:
        self._target(url)
        _key(secret)

    async def verify(self, url: str, secret: str, subscription_id: str) -> None:
        challenge = secrets.token_urlsafe(32)
        await self._post(
            url,
            secret,
            subscription_id,
            "msg_verification_" + secrets.token_hex(16),
            {"type": "verification", "challenge": challenge},
            challenge=challenge,
        )

    async def send(
        self,
        url: str,
        secret: str,
        subscription_id: str,
        event: dict,
        *,
        previous_secret: str | None = None,
    ) -> None:
        if not isinstance(event, dict) or "type" in event:
            raise DeliveryError("invalid_event")
        await self._post(
            url, secret, subscription_id, event.get("eventId"), event, previous_secret=previous_secret
        )

    async def _post(
        self, url, secret, subscription_id, msg_id, payload, *, challenge=None, previous_secret=None
    ):
        target = self._target(url)
        _identifier(subscription_id)
        _identifier(msg_id)
        try:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
                "utf-8"
            )
        except (TypeError, ValueError, RecursionError):
            raise DeliveryError("invalid_event") from None
        if len(body) > 256 * 1024:
            raise DeliveryError("payload_too_large")
        now = datetime.now(UTC)
        keys = [_key(secret)]
        if previous_secret is not None and previous_secret != secret:
            keys.append(_key(previous_secret))
        headers = {
            "Content-Type": "application/json",
            "Accept-Encoding": "identity",
            "webhook-id": msg_id,
            "webhook-timestamp": str(int(now.timestamp())),
            "webhook-signature": " ".join(Webhook(k).sign(msg_id, now, body) for k in keys),
            "X-MCP-Subscription-Id": subscription_id,
        }
        try:
            async with asyncio.timeout(10):
                connector = aiohttp.TCPConnector(
                    resolver=_PublicResolver(), use_dns_cache=False, force_close=True, ssl=True
                )
                async with (
                    aiohttp.ClientSession(
                        connector=connector,
                        trust_env=False,
                        auto_decompress=False,
                        cookie_jar=aiohttp.DummyCookieJar(),
                    ) as client,
                    client.post(target, data=body, headers=headers, allow_redirects=False) as response,
                ):
                    code = response.status
                    if not 200 <= code < 300:
                        retry = code in (408, 425, 429) or 500 <= code < 600
                        raise DeliveryError("http_error", code, retryable=retry)
                    if challenge is not None:
                        await _check_echo(response, challenge)
        except TimeoutError:
            raise DeliveryError("timeout", retryable=True) from None
        except aiohttp.ClientSSLError:
            raise DeliveryError("tls_error") from None
        except (aiohttp.ClientError, OSError, ValueError):
            raise DeliveryError("connection_failed", retryable=True) from None
