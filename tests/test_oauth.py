"""End-to-end OAuth flow over HTTP, against the real ASGI app."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from starlette.testclient import TestClient

from tests.fake_xplor import GOOD_CODE, FakeXplor
from xplor_mcp import store
from xplor_mcp.server import mcp

REDIRECT = "https://client.example/callback"
VERIFIER = "v" * 64


@pytest.fixture
def http(xplor: FakeXplor) -> Iterator[TestClient]:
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
