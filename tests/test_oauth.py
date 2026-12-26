"""In-process requests only. No real redirects or tokens."""

import base64
import hashlib
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastapi.testclient import TestClient

from gateway.oauth import REDIRECT, SCOPE, OAuth

ORIGIN = "https://wx.example.test"
RESOURCE = ORIGIN + "/mcp"
OWNER = "test-admin-key-only"
VERIFIER = "test-code-verifier-" * 3
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@pytest.fixture()
def client(tmp_path):
    oauth = OAuth(ORIGIN, str(tmp_path / "oauth.db"), lambda key: key == OWNER)
    app = FastAPI()
    app.include_router(oauth.router)
    app.state.oauth = oauth

    @app.post("/mcp")
    async def mcp(request: Request):
        return (
            Response(status_code=200)
            if oauth.authorized(request)
            else Response(status_code=401, headers=oauth.challenge())
        )

    with TestClient(app, base_url=ORIGIN, follow_redirects=False) as browser:
        yield browser


def registration(client):
    response = client.post(
        "/oauth/register",
        json={
            "redirect_uris": [REDIRECT],
            "token_endpoint_auth_method": "none",
            "client_name": "ChatGPT",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )
    assert response.status_code == 201
    assert "client_secret" not in response.json()
    return response.json()["client_id"]


def request_params(cid):
    return {
        "client_id": cid,
        "redirect_uri": REDIRECT,
        "resource": RESOURCE,
        "state": "hello+/=? <tag>",
        "code_challenge": CHALLENGE,
        "response_type": "code",
        "code_challenge_method": "S256",
        "scope": SCOPE,
    }


def consent(client, cid):
    page = client.get("/oauth/authorize", params=request_params(cid))
    assert page.status_code == 200
    assert page.headers["cache-control"] == "no-store"
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "same-origin"
    assert "HttpOnly" in page.headers["set-cookie"] and "Secure" in page.headers["set-cookie"]
    assert REDIRECT in page.text and "确认授权" in page.text and "<tag>" not in page.text
    return {
        "nonce": re.search('name="nonce" value="([^"]+)"', page.text)[1],
        "decision": "allow",
        "admin": OWNER,
    }


def approve(client, data):
    response = client.post("/oauth/authorize", data=data, headers={"Origin": ORIGIN})
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.split("?")[0] == REDIRECT and OWNER not in location
    params = parse_qs(urlsplit(location).query)
    assert params["iss"] == [ORIGIN]
    assert params["state"] == ["hello+/=? <tag>"]
    return params


def exchange_data(client, cid):
    code = approve(client, consent(client, cid))["code"][0]
    return {
        "client_id": cid,
        "code_verifier": VERIFIER,
        "code": code,
        "resource": RESOURCE,
        "redirect_uri": REDIRECT,
        "grant_type": "authorization_code",
    }


def check_token(client, token):
    return client.post("/mcp", headers={"Authorization": "Bearer " + token}).status_code


def test_metadata(client):
    r = client.post("/mcp")
    assert r.status_code == 401 and "oauth-protected-resource/mcp" in r.headers["WWW-Authenticate"]
    for suffix in ("", "/mcp"):
        metadata = client.get("/.well-known/oauth-protected-resource" + suffix).json()
        assert metadata["resource"] == RESOURCE
        assert metadata["authorization_servers"] == [ORIGIN]
    issuer = client.get("/.well-known/oauth-authorization-server").json()
    assert issuer["issuer"] == ORIGIN
    assert issuer["authorization_response_iss_parameter_supported"]
    assert issuer["code_challenge_methods_supported"] == ["S256"]
    assert issuer["registration_endpoint"] == ORIGIN + "/oauth/register"


def test_dcr_rejects_untrusted_redirects_and_unsupported_auth(client):
    for url in (
        REDIRECT + "?url=http://example.test",
        REDIRECT + "/",
        REDIRECT.replace("chatgpt.com", "chatgpt.com.example.test"),
        "http://localhost:3000",
    ):
        r = client.post("/oauth/register", json={"redirect_uris": [url]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"
    assert (
        client.post(
            "/oauth/register",
            json={
                "redirect_uris": [REDIRECT],
                "token_endpoint_auth_method": "client_secret_basic",
            },
        ).status_code
        == 400
    )


def test_authorization_constraints(client):
    p = request_params(registration(client))
    for key, val in (
        ("client_id", "anonymous"),
        ("response_type", "token"),
        ("resource", ORIGIN + "/another"),
        ("code_challenge_method", "plain"),
        ("code_challenge", "invalid"),
        ("scope", "extra"),
        ("state", ""),
        ("redirect_uri", REDIRECT + "/other"),
    ):
        assert client.get("/oauth/authorize", params={**p, key: val}).status_code == 400
    params = list(p.items()) + [("client_id", "duplicate")]
    assert client.get("/oauth/authorize", params=params).status_code == 400


def test_only_owner_can_approve(client):
    data = consent(client, registration(client))
    for origin in ("null", "https://untrusted.test", ""):
        assert client.post("/oauth/authorize", data=data, headers={"Origin": origin}).status_code == 403
    for key, val in (("admin", "wrong-key"), ("nonce", "not-this-nonce")):
        assert (
            client.post("/oauth/authorize", data={**data, key: val}, headers={"Origin": ORIGIN}).status_code
            == 403
        )
    assert approve(client, {**data, "decision": "deny", "admin": ""})["error"] == ["access_denied"]
    assert client.post("/oauth/authorize", data=data, headers={"Origin": ORIGIN}).status_code == 403


def test_brute_force_limit(client):
    data = {**consent(client, registration(client)), "admin": "wrong-key"}
    statuses = [
        client.post("/oauth/authorize", data=data, headers={"Origin": ORIGIN}).status_code for _ in range(7)
    ]
    assert statuses == [403] * 6 + [429]


def test_pkce_code_binding_and_revocation(client, tmp_path):
    cid = registration(client)
    grant = exchange_data(client, cid)
    wrong = {**grant, "code_verifier": "X" * 50}
    assert client.post("/oauth/token", data=wrong).status_code == 400
    grant = exchange_data(client, cid)
    for key, val in (
        ("resource", "https://example.test"),
        ("redirect_uri", REDIRECT + "/"),
        ("client_id", registration(client)),
    ):
        assert client.post("/oauth/token", data={**grant, key: val}).status_code == 400
    response = client.post("/oauth/token", data=grant)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    pair = response.json()
    assert pair["scope"] == SCOPE and pair["resource"] == RESOURCE
    for value in (pair["access_token"], pair["refresh_token"], grant["code"], OWNER):
        assert value.encode() not in (tmp_path / "oauth.db").read_bytes()
    assert client.post("/oauth/token", data=grant).status_code == 400
    assert check_token(client, pair["access_token"]) == 200
    for invalid in (pair["refresh_token"], OWNER, grant["code"], pair["access_token"] + "x"):
        assert check_token(client, invalid) == 401
    assert client.post("/mcp?access_token=" + pair["access_token"]).status_code == 401
    assert (
        client.post("/oauth/revoke", data={"client_id": cid, "token": pair["access_token"]}).status_code
        == 200
    )
    assert check_token(client, pair["access_token"]) == 401
    assert (
        client.post(
            "/oauth/token",
            data={"client_id": cid, "refresh_token": pair["refresh_token"], "grant_type": "refresh_token"},
        ).status_code
        == 400
    )


def test_token_rotation_and_refresh_reuse(client):
    cid = registration(client)
    first = client.post("/oauth/token", data=exchange_data(client, cid)).json()
    renew = {"client_id": cid, "refresh_token": first["refresh_token"], "grant_type": "refresh_token"}
    for key, val in (("resource", ORIGIN + "/wrong"), ("client_id", registration(client))):
        assert client.post("/oauth/token", data={**renew, key: val}).status_code == 400
    current = client.post("/oauth/token", data=renew).json()
    assert current["refresh_token"] != first["refresh_token"]
    assert check_token(client, first["access_token"]) == 401
    assert check_token(client, current["access_token"]) == 200
    assert client.post("/oauth/token", data=renew).status_code == 400
    assert check_token(client, current["access_token"]) == 401


def test_local_dev_origin(tmp_path):
    local = OAuth("http://127.0.0.1:3000", str(tmp_path / "db"), lambda _: False)
    assert local.resource == "http://127.0.0.1:3000/mcp"
    for bad in ("http://example.test", "https://user@example.test", ORIGIN + "/bad"):
        with pytest.raises(ValueError):
            OAuth(bad, str(tmp_path / "db"), lambda _: False)


def test_disconnect_revokes_pending_consents_codes_access_and_refresh_but_preserves_dcr(client):
    cid = registration(client)
    pair = client.post("/oauth/token", data=exchange_data(client, cid)).json()
    grant = exchange_data(client, cid)
    pending = consent(client, cid)
    client.app.state.oauth.revoke_all()
    assert check_token(client, pair["access_token"]) == 401
    assert (
        client.post(
            "/oauth/token",
            data={"client_id": cid, "grant_type": "refresh_token", "refresh_token": pair["refresh_token"]},
        ).status_code
        == 400
    )
    assert client.post("/oauth/token", data=grant).status_code == 400
    assert client.post("/oauth/authorize", data=pending, headers={"Origin": ORIGIN}).status_code == 400
    new_pair = client.post("/oauth/token", data=exchange_data(client, cid)).json()
    assert check_token(client, new_pair["access_token"]) == 200


@pytest.mark.parametrize("port", [1024, 3100, 65535])
def test_alternate_loopback_port_only_in_production(tmp_path, port):
    origin = f"http://127.0.0.1:{port}"
    oauth = OAuth(origin, str(tmp_path / "db"), lambda _: False, production=True)
    assert oauth.issuer == origin
    with pytest.raises(ValueError):
        OAuth(origin, str(tmp_path / "db"), lambda _: False)


@pytest.mark.parametrize(
    "bad",
    [
        "0.0.0.0:3100",
        "localhost:3100",
        "127.0.0.2:3100",
        "127.0.0.1:3100.evil.invalid",
        "user@127.0.0.1:3100",
        "127.0.0.1:3100/path",
        "127.0.0.1:3100?query",
        "127.0.0.1:3100#foo",
        "127.0.0.1:03100",
        "127.0.0.1:1023",
        "127.0.0.1:65536",
    ],
)
def test_deny_unsafe_production_http_origin(tmp_path, bad):
    with pytest.raises(ValueError):
        OAuth(f"http://{bad}", str(tmp_path / "db"), lambda _: False, production=True)
