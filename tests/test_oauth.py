"""End-to-end OAuth flow over HTTP, against the real ASGI app."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from tests.fake_xplor import GOOD_CODE, FakeXplor
from xplor_mcp import store
from xplor_mcp.login_pages import MAX_CODE_ATTEMPTS
from xplor_mcp.oauth import REFRESH_TOKEN_TTL, XplorOAuthProvider
from xplor_mcp.ratelimit import RateLimiter
from xplor_mcp.server import mcp, oauth_provider

REDIRECT = "https://client.example/callback"
VERIFIER = "v" * 64


@pytest.fixture
def http(xplor: FakeXplor, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(oauth_provider.login, "codes_per_email", RateLimiter(5, 3600))
    monkeypatch.setattr(oauth_provider.login, "codes_per_address", RateLimiter(20, 3600))
    with TestClient(mcp.http_app(), base_url="http://127.0.0.1:8000") as client:
        yield client


def register(http: TestClient, redirect: str = REDIRECT, name: str = "Test Client") -> dict:
    r = http.post("/register", json={"client_name": name, "redirect_uris": [redirect]})
    assert r.status_code == 201, r.text
    return r.json()


def authorize(http: TestClient, client: dict) -> str:
    """Start an authorization and return its transaction id."""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest())
    r = http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client["client_id"],
            "redirect_uri": client["redirect_uris"][0],
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
            "state": "xyz",
        },
        follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    return parse_qs(urlsplit(r.headers["location"]).query)["txn"][0]


def log_in(http: TestClient, client: dict) -> dict:
    """Run the whole flow and return the issued OAuth tokens."""
    txn = authorize(http, client)
    r = http.post("/xplor/login/start", data={"txn": txn, "email": "alex@example.com"})
    assert r.status_code == 200, r.text
    r = http.post(
        "/xplor/login/confirm", data={"txn": txn, "code": GOOD_CODE}, follow_redirects=False
    )
    assert r.status_code in (302, 303), r.text
    query = parse_qs(urlsplit(r.headers["location"]).query)
    assert query["state"] == ["xyz"]
    r = http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": client["redirect_uris"][0],
            "code_verifier": VERIFIER,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


def refresh(http: TestClient, client: dict, refresh_token: str):
    return http.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        },
    )


def test_full_login_stores_the_members_tokens(http: TestClient) -> None:
    tokens = log_in(http, register(http))
    assert tokens["access_token"]
    assert store.load("user-1") is not None


def test_refresh_token_is_single_use(http: TestClient) -> None:
    client = register(http)
    tokens = log_in(http, client)
    assert refresh(http, client, tokens["refresh_token"]).status_code == 200
    r = refresh(http, client, tokens["refresh_token"])
    assert r.status_code == 401  # FastMCP maps invalid_grant to 401
    assert r.json()["error"] == "invalid_grant"


def test_refresh_token_belongs_to_one_client(http: TestClient) -> None:
    tokens = log_in(http, register(http))
    assert refresh(http, register(http), tokens["refresh_token"]).status_code == 401


def test_mcp_endpoint_requires_a_token(http: TestClient) -> None:
    assert http.post("/mcp", json={}).status_code == 401


def start(http: TestClient, txn: str, email: str = "alex@example.com"):
    return http.post("/xplor/login/start", data={"txn": txn, "email": email})


def confirm(http: TestClient, txn: str, code: str):
    return http.post(
        "/xplor/login/confirm", data={"txn": txn, "code": code}, follow_redirects=False
    )


def test_login_page_names_the_client_and_its_destination(http: TestClient) -> None:
    txn = authorize(http, register(http, name="<b>Claude</b>"))
    r = http.get("/xplor/login", params={"txn": txn})
    assert "&lt;b&gt;Claude&lt;/b&gt;" in r.text
    assert "client.example" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_login_page_says_whose_site_it_is(http: TestClient) -> None:
    txn = authorize(http, register(http))
    page = http.get("/xplor/login", params={"txn": txn}).text
    assert "Log in to your Xplor Active account" in page
    assert "<strong>127.0.0.1</strong>, an unofficial connector" in page
    logo = http.get("/xplor/logo.png")
    assert logo.headers["content-type"] == "image/png"
    assert logo.content.startswith(b"\x89PNG")


def test_no_code_is_sent_without_a_real_authorization(http: TestClient, xplor: FakeXplor) -> None:
    assert http.get("/xplor/login", params={"txn": "made-up"}).status_code == 400
    assert start(http, "made-up").status_code == 400
    assert xplor.emails == []


def test_an_abandoned_login_expires(
    http: TestClient, xplor: FakeXplor, monkeypatch: pytest.MonkeyPatch
) -> None:
    txn = authorize(http, register(http))
    monkeypatch.setattr(oauth_provider.login._authorizations[txn], "expires_at", 0)
    assert start(http, txn).status_code == 400
    assert xplor.emails == []


def test_codes_are_rate_limited_per_email(http: TestClient, xplor: FakeXplor) -> None:
    client = register(http)
    statuses = [start(http, authorize(http, client)).status_code for _ in range(6)]
    assert statuses == [200] * 5 + [429]
    assert len(xplor.emails) == 5
    assert start(http, authorize(http, client), "sam@example.com").status_code == 200


def test_a_mistyped_code_can_be_corrected(http: TestClient) -> None:
    txn = authorize(http, register(http))
    start(http, txn)
    r = confirm(http, txn, "TYPO")
    assert r.status_code == 400
    assert "not valid" in r.text
    assert confirm(http, txn, GOOD_CODE).status_code == 303


def test_code_guessing_is_capped(http: TestClient) -> None:
    txn = authorize(http, register(http))
    start(http, txn)
    for _ in range(MAX_CODE_ATTEMPTS):
        assert "not valid" in confirm(http, txn, "TYPO").text
    assert "expired" in confirm(http, txn, GOOD_CODE).text
    assert store.load("user-1") is None


def test_cancel_tells_the_client(http: TestClient) -> None:
    txn = authorize(http, register(http))
    r = http.post("/xplor/login/cancel", data={"txn": txn}, follow_redirects=False)
    assert r.headers["location"] == f"{REDIRECT}?error=access_denied&state=xyz"
    assert start(http, txn).status_code == 400


@pytest.mark.parametrize(
    ("uri", "status"),
    [
        ("https://client.example/cb", 201),
        ("http://localhost:1234/cb", 201),
        ("http://127.0.0.1/cb", 201),
        ("cursor://anysphere.cursor/cb", 201),
        ("http://client.example/cb", 400),
        ("javascript:alert(1)", 400),
    ],
)
def test_redirect_uris_are_checked(http: TestClient, uri: str, status: int) -> None:
    r = http.post("/register", json={"client_name": "x", "redirect_uris": [uri]})
    assert r.status_code == status


def ping(http: TestClient, access_token: str) -> int:
    """Status of an authenticated MCP request: 401 when the token is refused."""
    return http.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json, text/event-stream",
        },
    ).status_code


def test_tokens_survive_a_restart(http: TestClient, xplor: FakeXplor) -> None:
    client = register(http)
    tokens = log_in(http, client)
    restarted = XplorOAuthProvider(base_url="http://127.0.0.1:8000")
    assert asyncio.run(restarted.load_access_token(tokens["access_token"])) is not None
    info = asyncio.run(restarted.get_client(client["client_id"]))
    assert info is not None
    assert asyncio.run(restarted.load_refresh_token(info, tokens["refresh_token"])) is not None


def test_tokens_are_not_stored_in_clear(http: TestClient, data_dir: Path) -> None:
    tokens = log_in(http, register(http))
    database = (data_dir / "xplor-mcp.db").read_bytes()
    assert tokens["access_token"].encode() not in database
    assert tokens["refresh_token"].encode() not in database


def test_expired_tokens_are_refused_and_purged(
    http: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = register(http)
    tokens = log_in(http, client)
    later = time.time() + REFRESH_TOKEN_TTL + 10
    monkeypatch.setattr(store.time, "time", lambda: later)
    assert store.load_oauth_token(tokens["access_token"], "access") is None
    assert store.load_oauth_token(tokens["refresh_token"], "refresh") is None


def test_revoking_one_token_ends_the_whole_grant(http: TestClient) -> None:
    client = register(http)
    first = log_in(http, client)
    second = refresh(http, client, first["refresh_token"]).json()
    assert ping(http, first["access_token"]) != 401
    r = http.post(
        "/revoke",
        data={
            "token": second["refresh_token"],
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        },
    )
    assert r.status_code == 200
    assert ping(http, first["access_token"]) == 401
    assert ping(http, second["access_token"]) == 401
    assert refresh(http, client, second["refresh_token"]).status_code == 401


def test_healthz(http: TestClient) -> None:
    assert http.get("/healthz").text == "ok"
