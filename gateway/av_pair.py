"""Public verifier for an optional, operator-configured MagpieX workspace."""

import re

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HTTPS = re.compile(rf"https://(?:{_LABEL}\.)+[a-z][a-z0-9-]{{0,61}}[a-z0-9]")
_HEX = re.compile("[a-f0-9]{64}")


def valid_origin(origin):
    # Only a bare canonical HTTPS DNS name on port 443. Never accept URL components.
    return len(origin) <= 261 and _HTTPS.fullmatch(origin) is not None


def verification_key(config, origin, target):
    """Missing, malformed or unrelated configuration leaves the gateway unpaired."""
    parts = config.split(":", 3)
    if len(parts) != 4:
        return None
    version, thread_digest, public, pinned = parts
    if (
        version != "v1"
        or not valid_origin(origin)
        or pinned != origin
        or not _HEX.fullmatch(thread_digest)
        or thread_digest != target
        or not _HEX.fullmatch(public)
        or public == "0" * 64
    ):
        return None
    return bytes.fromhex(public)
