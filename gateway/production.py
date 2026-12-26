"""Startup invariants for a single persistent, owner-operated deployment."""

import base64
import os
import re
import secrets
from pathlib import Path

from .store import digest


def validate_layout(cfg, runner, origin):
    if not runner or not origin or cfg.get("GATEWAY_MODE") != "live":
        raise ValueError("Production requires live mode, a public origin and a pinned Cloud session")
    root = Path(cfg.get("GATEWAY_VOLUME_ROOT", ""))
    folders = [Path(cfg["STATE_DIR"]), Path(runner.home)]
    if not root.is_absolute() or folders != [root / "gateway", root / "codex-home"]:
        raise ValueError("Use the production volume layout")
    # The image entrypoint also checks /proc/self/mountinfo before dropping privileges.
    for path in folders:
        if path.resolve() != path or not path.is_dir():
            raise ValueError("Missing production data directory")
        info = path.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError("Expected private production data directories")
    if not os.path.isfile(runner.binary) or not os.access(runner.binary, os.X_OK):
        raise ValueError("Missing Codex CLI")
    if cfg.get("PILOT_TOKEN_SHA256") or cfg.get("PILOT_EXPIRES"):
        raise ValueError("Production may not use pilot credentials")
    # Render generates random base64. Both standard and URL-safe alphabets are valid.
    value = cfg.get("DATA_KEY", "")
    if not re.fullmatch(r"[a-zA-Z0-9_+/\-]{43}=?", value) or value == cfg.get("ADMIN_KEY"):
        raise ValueError("Use a separate random 256-bit DATA_KEY")
    return base64.urlsafe_b64encode(base64.urlsafe_b64decode(value.rstrip("=") + "="))


def check_files(directory):
    marker = directory / ".volume"
    files = [directory / item for item in ("gateway.db", "oauth.db")]
    if any(path.is_symlink() for path in [marker, *files]):
        raise ValueError("Unsafe data volume")
    if marker.exists() and any(not path.is_file() or not path.stat().st_size for path in files):
        raise ValueError("Data files missing. Restore the original volume before starting.")


def pin_storage(store, directory, thread_id):
    # A partially restored database must not silently become a new binding.
    marker = directory / ".volume"
    if store.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Database failed integrity check")
    token = store.get("volume_tag")
    target = digest(thread_id)
    if token is not None:
        if not marker.exists() or marker.read_text() != token or store.get("pinned_thread") != target:
            raise ValueError("Production volume or target changed. Verify the original settings.")
        return
    if (
        marker.exists()
        or store.get("account")
        or store.get("cloud_route")
        or store.stats()["subscriptions"]
    ):
        raise ValueError("Use a separate, empty volume for initial production setup")
    token = secrets.token_hex(24)
    with store.db:
        store.put("volume_tag", token)
        store.put("pinned_thread", target)
    with marker.open("x") as file:
        file.write(token)
        file.flush()
        os.fsync(file.fileno())
