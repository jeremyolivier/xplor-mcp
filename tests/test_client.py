from __future__ import annotations

import time

import httpx2
import pytest

from tests.fake_xplor import GOOD_CODE, FakeXplor, slot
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


def test_slots_cover_the_whole_period_across_empty_days() -> None:
    fake = FakeXplor()
    days = ["2026-12-28", "2026-12-31", "2027-01-04", "2027-01-11", "2027-01-12", "2027-01-31"]
    fake.slots = [slot(day, day, "WOD") for day in [*days, "2027-02-01"]]
    with _client(fake) as client:
        assert [s.id for s in client.list_slots("acc-1", "2026-12-28", "2027-01-31")] == days
        assert fake.windows == [
            ("2026-12-28", "2027-01-11"),
            ("2027-01-12", "2027-01-26"),
            ("2027-01-27", "2027-01-31"),
        ]
        assert [s.id for s in client.list_slots("acc-1", "2026-12-31", "2026-12-31")] == days[1:2]


def test_a_class_returned_twice_is_listed_once() -> None:
    fake = FakeXplor()
    fake.slots = [slot("same", "2026-10-20", "WOD"), slot("same", "2026-11-10", "WOD")]
    with _client(fake) as client:
        assert len(client.list_slots("acc-1", "2026-10-20", "2026-11-20")) == 1
    assert len(fake.windows) == 3


def test_network_failure_becomes_an_xplor_error() -> None:
    def fail(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("boom", request=request)

    with (
        XplorClient(device_id="test", transport=httpx2.MockTransport(fail)) as client,
        pytest.raises(XplorError, match="unreachable") as caught,
    ):
        client.request_login_code("alex@example.com")
    assert not caught.value.rejected
