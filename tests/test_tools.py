from __future__ import annotations

import asyncio
import time
from datetime import date
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from fastmcp.server.auth.auth import AccessToken

from tests.fake_xplor import FakeXplor, slot
from xplor_mcp import server, store
from xplor_mcp.client import TokenSet


@pytest.fixture(autouse=True)
def member(xplor: FakeXplor, monkeypatch: pytest.MonkeyPatch) -> None:
    token = AccessToken(token="t", client_id="c", scopes=[], subject="user-1")
    monkeypatch.setattr(server, "get_access_token", lambda: token)
    monkeypatch.setattr(server, "_today", lambda: date(2026, 10, 20))
    store.save(TokenSet("access-0", "refresh-0", "user-1", time.time() + 600))


def call(tool: str, **arguments: Any) -> Any:
    async def run() -> Any:
        async with Client(server.mcp) as client:
            return (await client.call_tool(tool, arguments)).data

    return asyncio.run(run())


def test_whoami() -> None:
    assert call("whoami") == {"name": "Alex Demo", "clubs": [{"id": "acc-1", "name": "Demo Gym"}]}


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({}, ["a/1+=", "b/2+=", "c/3+="]),
        ({"to_date": "2026-10-21"}, ["a/1+=", "b/2+="]),
        ({"activity": "wod"}, ["a/1+=", "c/3+="]),
        ({"activity": "wod", "only_bookable": True}, ["a/1+="]),
    ],
)
def test_list_slots_filters(filters: dict[str, Any], expected: list[str]) -> None:
    assert [s["id"] for s in call("list_slots", from_date="2026-10-20", **filters)] == expected


def test_list_slots_rejects_bad_dates() -> None:
    with pytest.raises(ToolError):
        call("list_slots", from_date="tomorrow")
    with pytest.raises(ToolError, match="before"):
        call("list_slots", from_date="2026-10-20", to_date="2026-10-19")
    with pytest.raises(ToolError, match="92 days at most"):
        call("list_slots", from_date="2026-10-20", to_date="2027-01-20")
    assert len(call("list_slots", from_date="2026-10-20", to_date="2027-01-19")) == 3


def test_list_slots_returns_the_whole_period(xplor: FakeXplor) -> None:
    xplor.slots.append(slot("later", "2026-11-15", "WOD"))
    listed = call("list_slots", from_date="2026-10-20", to_date="2026-11-15")
    assert [s["id"] for s in listed] == ["a/1+=", "b/2+=", "c/3+=", "later"]


def test_upcoming_bookings_drops_empty_fields() -> None:
    assert call("upcoming_bookings") == [{"id": "c/3+=", "startDate": "2026-10-22T18:00:00Z"}]


def test_book_and_cancel(xplor: FakeXplor) -> None:
    assert call("book", slot_id="a/1+=") == "booked"
    assert call("cancel", slot_id="a/1+=") == "cancelled"
    assert [path.rsplit("/", 1)[1] for method, path in xplor.calls if method == "POST"] == [
        "book",
        "cancel",
    ]


def test_book_refuses_a_class_that_cannot_be_booked(xplor: FakeXplor) -> None:
    xplor.slots.append(slot("d/4+=", "2026-10-23", "Yoga", bookable=False))
    with pytest.raises(ToolError, match="Yoga.*full, or booking is closed"):
        call("book", slot_id="d/4+=")
    xplor.slots.append(slot("f/6+=", "2026-11-03", "Pilates", bookable=False))
    with pytest.raises(ToolError, match="Pilates.*full, or booking is closed"):
        call("book", slot_id="f/6+=")
    with pytest.raises(ToolError, match="Already booked: WOD"):
        call("book", slot_id="c/3+=")
    assert not [path for method, path in xplor.calls if method == "POST"]


def test_book_leaves_unlisted_classes_to_xplor(xplor: FakeXplor) -> None:
    assert call("book", slot_id="later") == "booked"
    assert xplor.calls[-1][1].endswith("/later/book")


def test_book_class_finds_the_slot_on_the_club_clock(xplor: FakeXplor) -> None:
    # 18:00 UTC is 20:00 in Paris in October.
    assert call("book_class", activity="hyrox", day="2026-10-21", time="20:00") == (
        "booked: Hyrox, 2026-10-21 20:00, Main room"
    )
    assert xplor.calls[-1][1].endswith("/b/2+=/book")


def test_book_class_accepts_times_without_an_offset(xplor: FakeXplor) -> None:
    xplor.slots[1]["startDate"] = "2026-10-21T18:00:00"
    assert "18:00" in call("book_class", activity="hyrox", day="2026-10-21", time="18:00")


def test_book_class_prefers_the_exact_name(xplor: FakeXplor) -> None:
    xplor.slots.append(slot("e/5+=", "2026-10-20", "WOD Team"))
    call("book_class", activity="wod", day="2026-10-20", time="20:00")
    assert xplor.calls[-1][1].endswith("/a/1+=/book")


@pytest.mark.parametrize(
    ("activity", "day", "time", "message"),
    [
        ("yoga", "2026-10-20", "20:00", "No class matches.*20:00 WOD"),
        ("wod", "2026-10-20", "18:00", "No class matches.*20:00 WOD"),
        ("wod", "2026-10-25", "20:00", "none that day"),
        ("wo", "2026-10-20", "20:00", "Several classes match.*WOD.*WOD Team"),
        ("wod", "2026-10-22", "20:00", "Already booked"),
        ("wod", "2026-10-20", "8pm", "time"),
    ],
)
def test_book_class_never_guesses(
    xplor: FakeXplor, activity: str, day: str, time: str, message: str
) -> None:
    xplor.slots.append(slot("e/5+=", "2026-10-20", "WOD Team"))
    with pytest.raises(ToolError, match=message):
        call("book_class", activity=activity, day=day, time=time)
    assert not [path for method, path in xplor.calls if method == "POST"]


def test_several_clubs_need_a_choice(xplor: FakeXplor) -> None:
    xplor.accounts.append({"id": "acc-2", "club": {"name": "Other Gym"}})
    with pytest.raises(ToolError, match="Other Gym"):
        call("book", slot_id="a/1+=")
    with pytest.raises(ToolError, match="Unknown club_id"):
        call("book", slot_id="a/1+=", club_id="nope")
    call("book", slot_id="a/1+=", club_id="acc-2")
    assert "/user_accounts/acc-2/" in xplor.calls[-1][1]


def test_logged_out_member_is_told_to_reconnect() -> None:
    store.clear("user-1")
    with pytest.raises(ToolError, match="reconnect"):
        call("whoami")


def test_only_booking_tools_are_declared_as_writing() -> None:
    async def run() -> dict[str, tuple[bool | None, bool | None]]:
        async with Client(server.mcp) as client:
            hints = {tool.name: tool.annotations for tool in await client.list_tools()}
        return {name: (h.read_only_hint, h.destructive_hint) for name, h in hints.items() if h}

    assert asyncio.run(run()) == {
        "whoami": (True, None),
        "list_slots": (True, None),
        "upcoming_bookings": (True, None),
        "book": (False, False),
        "book_class": (False, False),
        "cancel": (False, True),
    }
