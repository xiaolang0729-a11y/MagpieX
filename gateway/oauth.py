"""Single-owner MCP OAuth 2.1 authorization server for ChatGPT Cloud.

Only the ChatGPT redirect documented for RFC 9207 issuers is supported.
Clients are public (DCR + S256), not holders of the owner's admin secret.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import contextmanager
from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
SCOPE = "wechat"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400
FLOW_TTL = 300
HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
        "form-action 'self' https://chatgpt.com; style-src 'unsafe-inline'"
    ),
}


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _error(name="invalid_request", code=400):
    return JSONResponse({"error": name}, status_code=code, headers=HEADERS)


async def _body(req: Request, *, registration=False):
    media = "application/json" if registration else "application/x-www-form-urlencoded"
    if req.headers.get("content-type", "").split(";")[0].strip().lower() != media:
        return {}
    raw = bytearray()
    async for chunk in req.stream():
        if len(raw) + len(chunk) > 16384:
            return {}
        raw.extend(chunk)
    try:
        if registration:
            obj = json.loads(raw.decode())
            return obj if isinstance(obj, dict) else {}
        parts = parse_qsl(
            raw.decode(), keep_blank_values=True, max_num_fields=32, strict_parsing=True, errors="strict"
        )
        return dict(parts) if len(parts) == len(dict(parts)) else {}
    except (ValueError, RecursionError):
        return {}


class OAuth:
    def __init__(
        self, public_url: str, db_path: str, check_admin: Callable[[str], bool], *, production=False
    ):
        self.issuer = public_url.rstrip("/")
        origin = urlsplit(self.issuer)
        # Production uses the same private DB but never mounts the MCP authorization routes.
        local = self.issuer == "http://127.0.0.1:3000" or (
            production
            and re.fullmatch(r"http://127\.0\.0\.1:[1-9][0-9]{3,4}", self.issuer)
            and 1024 <= origin.port <= 65535
        )
        if (origin.scheme != "https" and not local) or (
            not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or origin.path
            or origin.query
            or origin.fragment
            or not re.fullmatch(r"https?://[a-zA-Z0-9.-]+(?::[0-9]+)?", self.issuer)
        ):
            raise ValueError("Expected a public HTTPS origin or supported loopback address")
        self.resource = self.issuer + "/mcp"
        self._secure = origin.scheme == "https"
        self._cookie = "__Host-wx-consent" if self._secure else "wx-consent"
        self._check_admin = check_admin
        self._path = db_path
        self._limits = defaultdict(deque)
        with self._db() as db:
            db.executescript("""
              CREATE TABLE IF NOT EXISTS clients (
                client TEXT PRIMARY KEY, expires INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS approvals (
                nonce TEXT PRIMARY KEY, client TEXT, state TEXT,
                challenge TEXT, audience TEXT, expires INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS codes (
                digest TEXT PRIMARY KEY, client TEXT, challenge TEXT,
                audience TEXT, expires INTEGER NOT NULL);
              CREATE TABLE IF NOT EXISTS tokens (
                digest TEXT PRIMARY KEY, client TEXT, kind TEXT, family TEXT,
                audience TEXT, scope TEXT, expires INTEGER NOT NULL, used INTEGER DEFAULT 0);
              CREATE INDEX IF NOT EXISTS token_family ON tokens(family);
            """)
        r = self.router = APIRouter()
        r.get("/.well-known/oauth-protected-resource")(self.protected)
        r.get("/.well-known/oauth-protected-resource/mcp")(self.protected)
        r.get("/.well-known/oauth-authorization-server")(self.discovery)
        r.post("/oauth/register")(self.register)
        r.get("/oauth/authorize")(self.authorize)
        r.post("/oauth/authorize")(self.confirm)
        r.post("/oauth/token")(self.token)
        r.post("/oauth/revoke")(self.revoke)

    @contextmanager
    def _db(self, write=False):
        db = sqlite3.connect(self._path, timeout=3)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                    for table in ("clients", "approvals", "codes", "tokens"):
                        db.execute(f"DELETE FROM {table} WHERE expires <= ?", (int(time.time()),))
                yield db
        finally:
            db.close()

    def _limit(self, req, key, count, window=60):
        # Use the ASGI peer, not attacker-controlled forwarded headers.
        now = time.monotonic()
        ip = req.client.host if req.client else "unknown"
        if len(self._limits) >= 4096:
            self._limits = defaultdict(
                deque, {k: v for k, v in self._limits.items() if v and v[-1] > now - 300}
            )
            if len(self._limits) >= 4096 and (ip, key) not in self._limits:
                return True
        attempts = self._limits[ip, key]
        while attempts and attempts[0] <= now - window:
            attempts.popleft()
        if len(attempts) >= count:
            return True
        attempts.append(now)
        return False

    def protected(self):
        return {
            "resource": self.resource,
            "authorization_servers": [self.issuer],
            "scopes_supported": [SCOPE],
            "bearer_methods_supported": ["header"],
        }

    def discovery(self):
        base = self.issuer + "/oauth/"
        return {
            "issuer": self.issuer,
            "authorization_response_iss_parameter_supported": True,
            "registration_endpoint": base + "register",
            "authorization_endpoint": base + "authorize",
            "token_endpoint": base + "token",
            "revocation_endpoint": base + "revoke",
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": [SCOPE],
        }

    def challenge(self):
        return {
            "WWW-Authenticate": (
                f'Bearer resource_metadata="{self.issuer}/.well-known/oauth-protected-resource/mcp", '
                f'scope="{SCOPE}"'
            ),
            "Cache-Control": "no-store",
        }

    def revoke_all(self) -> None:
        """Invalidate all owner grants, including pending browser and code exchanges."""
        with self._db(True) as db:
            db.execute("DELETE FROM approvals")
            db.execute("DELETE FROM codes")
            db.execute("DELETE FROM tokens")

    def authorized(self, request: Request) -> bool:
        headers = request.headers.getlist("authorization")
        if len(headers) != 1:
            return False
        match = re.fullmatch(r"(?i:Bearer) ([A-Za-z0-9_-]{43})", headers[0])
        if not match:
            return False
        with self._db() as db:
            return (
                db.execute(
                    """
                SELECT 1 FROM tokens WHERE digest=? AND kind='access' AND audience=?
                AND scope=? AND expires>? AND used=0
            """,
                    (_hash(match[1]), self.resource, SCOPE, int(time.time())),
                ).fetchone()
                is not None
            )

    async def register(self, request: Request):
        if self._limit(request, "register", 12):
            return _error("temporarily_unavailable", 429)
        p = await _body(request, registration=True)
        if p.get("redirect_uris") != [REDIRECT]:
            return _error("invalid_redirect_uri")
        grants = p.get("grant_types", ["authorization_code", "refresh_token"])
        if (
            p.get("token_endpoint_auth_method", "none") != "none"
            or p.get("response_types", ["code"]) != ["code"]
            or p.get("scope", SCOPE) not in ("", SCOPE)
            or not isinstance(grants, list)
            or "authorization_code" not in grants
            or any(g not in ("authorization_code", "refresh_token") for g in grants)
        ):
            return _error("invalid_client_metadata")
        cid, now = secrets.token_urlsafe(24), int(time.time())
        with self._db(True) as db:
            db.execute("INSERT INTO clients VALUES (?, ?)", (cid, now + 365 * 86400))
        return JSONResponse(
            {
                "client_id": cid,
                "client_id_issued_at": now,
                "redirect_uris": [REDIRECT],
                "grant_types": ["authorization_code", "refresh_token"],
                "scope": SCOPE,
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
            status_code=201,
            headers=HEADERS,
        )

    async def authorize(self, request: Request):
        if self._limit(request, "authorize", 30):
            return _error("temporarily_unavailable", 429)
        p = request.query_params
        if (
            len(request.url.query) > 8192
            or len(p.multi_items()) != len(p)
            or p.get("response_type") != "code"
            or p.get("redirect_uri") != REDIRECT
            or p.get("resource") != self.resource
            or p.get("scope", SCOPE) != SCOPE
            or p.get("code_challenge_method") != "S256"
            or not p.get("state")
            or not re.fullmatch(r"[a-zA-Z0-9_-]{43}", p.get("code_challenge", ""))
        ):
            return _error()
        nonce = secrets.token_urlsafe(32)
        with self._db(True) as db:
            if not db.execute("SELECT 1 FROM clients WHERE client=?", (p.get("client_id"),)).fetchone():
                return _error("invalid_client")
            db.execute(
                "INSERT INTO approvals VALUES (?, ?, ?, ?, ?, ?)",
                (
                    _hash(nonce),
                    p["client_id"],
                    p["state"],
                    p["code_challenge"],
                    self.resource,
                    int(time.time()) + FLOW_TTL,
                ),
            )
        response = HTMLResponse(
            f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>授权微信接入服务</title>
<style>
body{{font:16px/1.65 system-ui,sans-serif;color:#18372c;background:#f5f8f6;margin:0 auto;max-width:29rem;padding:9vh 6vw}}
main{{border-radius:18px;background:white;padding:1.7rem;border:1px solid #dbe8e1}}
h1{{font-size:1.45rem;line-height:1.4;margin:.1rem 0 1rem}}
small{{color:#4f6b60;overflow-wrap:anywhere}}
input,button{{font:inherit;box-sizing:border-box;border-radius:8px;padding:.55rem .8rem;border:1px solid #b7ccc2}}
input{{width:100%;margin:.35rem 0 1rem}}button{{cursor:pointer;background:#fff;color:#163c2e}}
button:first-of-type{{background:#146245;color:white;border-color:#146245}}
</style><main><h1>允许 ChatGPT 连接微信接入服务？</h1>
<p>连接后，ChatGPT 可订阅新消息、读取你交给此服务的微信内容，并向已绑定的微信账号回复。</p>
<p>仅在你刚刚主动从自己的 ChatGPT 发起连接时授权。请核对域名。这里无需提供微信密码或验证码。</p>
<small>返回地址<br>{REDIRECT}</small>
<form method="post" action="/oauth/authorize">
<input type="hidden" name="nonce" value="{nonce}">
<label>接入服务管理员密钥<input type="password" name="admin" required autocomplete="off" maxlength="512"></label>
<button type="submit" name="decision" value="allow">确认授权</button>
<button type="submit" name="decision" value="deny" formnovalidate>取消</button>
</form></main></html>""",
            headers={**HEADERS, "Referrer-Policy": "same-origin"},
        )
        response.set_cookie(
            self._cookie,
            nonce,
            max_age=FLOW_TTL,
            httponly=True,
            secure=self._secure,
            samesite="strict",
            path="/",
        )
        return response

    async def confirm(self, request: Request):
        if request.headers.get("origin") != self.issuer:
            return _error("access_denied", 403)
        p = await _body(request)
        nonce = p.get("nonce", "")
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{43}", nonce)
            or not secrets.compare_digest(nonce.encode(), request.cookies.get(self._cookie, "").encode())
            or p.get("decision") not in ("allow", "deny")
        ):
            return _error("access_denied", 403)
        if p["decision"] == "allow":
            if self._limit(request, "confirm", 6, 300):
                return _error("temporarily_unavailable", 429)
            key = p.get("admin", "")
            if not key.isascii() or not 1 <= len(key) <= 512 or not self._check_admin(key):
                return HTMLResponse(
                    '<html lang="zh-CN"><meta charset="utf-8"><p>授权未通过。请返回并检查管理员密钥。</p></html>',
                    status_code=403,
                    headers=HEADERS,
                )
        with self._db(True) as db:
            flow = db.execute(
                "DELETE FROM approvals WHERE nonce=? AND audience=? RETURNING *",
                (_hash(nonce), self.resource),
            ).fetchone()
            if not flow:
                return _error("invalid_request")
            params = {"state": flow["state"], "iss": self.issuer}
            if p["decision"] == "deny":
                params["error"] = "access_denied"
            else:
                code = secrets.token_urlsafe(32)
                db.execute(
                    "INSERT INTO codes VALUES (?,?,?,?,?)",
                    (_hash(code), flow["client"], flow["challenge"], self.resource, int(time.time()) + 90),
                )
                params["code"] = code
        result = RedirectResponse(REDIRECT + "?" + urlencode(params), status_code=303, headers=HEADERS)
        result.delete_cookie(self._cookie, path="/", secure=self._secure, httponly=True, samesite="strict")
        return result

    async def token(self, request: Request):
        if self._limit(request, "token", 60):
            return _error("temporarily_unavailable", 429)
        p = await _body(request)
        cid, grant = p.get("client_id"), p.get("grant_type")
        if not cid or "authorization" in request.headers or "client_secret" in p:
            return _error("invalid_client")
        if p.get("scope", SCOPE) != SCOPE:
            return _error("invalid_scope")
        if grant not in ("authorization_code", "refresh_token"):
            return _error("unsupported_grant_type")
        if p.get("resource", self.resource if grant == "refresh_token" else None) != self.resource:
            return _error("invalid_target")
        now = int(time.time())
        with self._db(True) as db:
            if not db.execute("SELECT 1 FROM clients WHERE client=?", (cid,)).fetchone():
                return _error("invalid_client")
            if grant == "authorization_code":
                verifier = p.get("code_verifier", "")
                if p.get("redirect_uri") != REDIRECT or not re.fullmatch(
                    r"[-a-zA-Z0-9._~]{43,128}", verifier
                ):
                    return _error("invalid_grant")
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                    .decode()
                    .rstrip("=")
                )
                code = db.execute(
                    "DELETE FROM codes WHERE digest=? AND client=? AND audience=? RETURNING challenge",
                    (_hash(p.get("code", "")), cid, self.resource),
                ).fetchone()
                if not code or not secrets.compare_digest(code["challenge"], challenge):
                    return _error("invalid_grant")
                family = secrets.token_urlsafe(24)
            else:
                digest = _hash(p.get("refresh_token", ""))
                tok = db.execute(
                    """SELECT family, used FROM tokens
                    WHERE digest=? AND kind='refresh' AND client=? AND audience=? AND scope=?""",
                    (digest, cid, self.resource, SCOPE),
                ).fetchone()
                if not tok:
                    return _error("invalid_grant")
                family = tok["family"]
                if tok["used"]:
                    db.execute("DELETE FROM tokens WHERE family=?", (family,))
                    return _error("invalid_grant")
                db.execute("UPDATE tokens SET used=1 WHERE digest=?", (digest,))
                db.execute("DELETE FROM tokens WHERE family=? AND kind='access'", (family,))
            access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            for value, kind, ttl in ((access, "access", ACCESS_TTL), (refresh, "refresh", REFRESH_TTL)):
                db.execute(
                    "INSERT INTO tokens VALUES (?,?,?,?,?,?,?,0)",
                    (_hash(value), cid, kind, family, self.resource, SCOPE, now + ttl),
                )
            db.execute("UPDATE clients SET expires=? WHERE client=?", (now + 365 * 86400, cid))
        return JSONResponse(
            {
                "access_token": access,
                "token_type": "Bearer",
                "expires_in": ACCESS_TTL,
                "refresh_token": refresh,
                "scope": SCOPE,
                "resource": self.resource,
            },
            headers=HEADERS,
        )

    async def revoke(self, request: Request):
        if self._limit(request, "revoke", 60):
            return _error("temporarily_unavailable", 429)
        p = await _body(request)
        if not p.get("client_id") or not p.get("token"):
            return _error()
        with self._db(True) as db:
            db.execute(
                """DELETE FROM tokens WHERE family IN (
                SELECT family FROM tokens WHERE digest=? AND client=? AND audience=?)""",
                (_hash(p["token"]), p["client_id"], self.resource),
            )
        return Response(status_code=200, headers=HEADERS)
