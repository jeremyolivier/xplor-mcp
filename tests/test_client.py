from __future__ import annotations

import time

import httpx2
import pytest

from tests.fake_xplor import GOOD_CODE, FakeXplor
from xplor_mcp.client import TokenSet, XplorClient, XplorError


def _client(fake: FakeXplor, expires_at: float | None = None) -> XplorClient:
    client = XplorClient(device_id="test", transport=fake.transport)
    client.load_tokens(TokenSet("access-0", "refresh-0", "user-1", expires_at or time.time() + 600))
    return client


def test_login_flow() -> None:
    fake = FakeXplor()
    with XplorClient(device_id="test", transport=fake.transport) as client:
        request_id, secret = client.request_login_code("alex@example.com")
        tokens = client.confirm_login_code(request_id, secret, GOOD_CODE, "alex@example.com")
    assert tokens.user_id == "user-1"
    assert not tokens.expired


def test_wrong_code_raises() -> None:
    fake = FakeXplor()
    with (
        XplorClient(device_id="test", transport=fake.transport) as client,
        pytest.raises(XplorError, match="400"),
    ):
        client.confirm_login_code("req-1", "s3cret", "nope", "alex@example.com")


def test_not_logged_in() -> None:
    with (
        XplorClient(device_id="test", transport=FakeXplor().transport) as client,
        pytest.raises(XplorError, match="not logged in"),
    ):
        client.me()


def test_expired_token_is_refreshed_before_the_call() -> None:
    fake = FakeXplor()
    with _client(fake, expires_at=1) as client:
        client.me()
        assert client.tokens.access_token == "access-1"
    assert fake.refreshes == 1


def test_slots_are_parsed_and_ids_are_escaped() -> None:
    fake = FakeXplor()
    with _client(fake) as client:
        slots = client.list_slots("acc-1", "2026-10-21")
        assert [s.activity for s in slots] == ["Hyrox", "WOD"]
        client.book("acc-1", slots[0].id)
        client.cancel("acc-1", slots[0].id)
    assert fake.calls[-2:] == [
        ("POST", "/members/v2/user_accounts/acc-1/bookings/slots/b/2+=/book"),
        ("POST", "/members/v2/user_accounts/acc-1/bookings/slots/b/2+=/cancel"),
    ]


def test_network_failure_becomes_an_xplor_error() -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("boom", request=request)

    with (
        XplorClient(device_id="test", transport=httpx2.MockTransport(fail)) as client,
        pytest.raises(XplorError, match="unreachable") as caught,
    ):
        client.request_login_code("alex@example.com")
    assert not caught.value.rejected
