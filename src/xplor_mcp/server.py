"""MCP server exposing the Xplor Active API."""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from mcp.types import Icon, ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

from xplor_mcp.client import SLOTS_WINDOW_DAYS, Slot, XplorClient, XplorError
from xplor_mcp.oauth import XplorOAuthProvider
from xplor_mcp.session import renew
from xplor_mcp.store import device_id, load

BASE_URL = os.environ.get("XPLOR_MCP_BASE_URL", "http://127.0.0.1:8000")
TIMEZONE = ZoneInfo(os.environ.get("XPLOR_MCP_TIMEZONE", "Europe/Paris"))
MAX_LIST_DAYS = 92  # keeps one list_slots call to a few requests to Xplor
_ICON_PATH = Path(__file__).parent / "static" / "icon.svg"
_ICON_URL = f"{BASE_URL.rstrip('/')}/favicon.ico"

oauth_provider = XplorOAuthProvider(base_url=BASE_URL)
mcp = FastMCP(
    "xplor",
    auth=oauth_provider,
    website_url=BASE_URL,
    icons=[Icon(src=_ICON_URL, mime_type="image/svg+xml", sizes=["any"])],
    instructions=(
        "Provides access to a member's CrossFit gym account via the Xplor "
        "Active platform. Exposes tools to identify the logged-in member, "
        "browse bookable class slots, list upcoming bookings, and book or "
        "cancel a class. Ask the member before booking or cancelling."
    ),
)


@mcp.custom_route("/favicon.ico", methods=["GET"])
async def _favicon(request: Request) -> Response:
    return Response(_ICON_PATH.read_text(), media_type="image/svg+xml")


@mcp.custom_route("/healthz", methods=["GET"])
async def _healthz(request: Request) -> Response:
    return PlainTextResponse("ok")


_login = oauth_provider.login
mcp.custom_route("/xplor/logo.png", methods=["GET"])(_login.logo)
mcp.custom_route("/xplor/login", methods=["GET"])(_login.page)
mcp.custom_route("/xplor/login/start", methods=["POST"])(_login.start)
mcp.custom_route("/xplor/login/confirm", methods=["POST"])(_login.confirm)
mcp.custom_route("/xplor/login/cancel", methods=["POST"])(_login.cancel)


READ = ToolAnnotations(read_only_hint=True, open_world_hint=True)
BOOK = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True)
CANCEL = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True)

ClubId = Annotated[
    str | None,
    Field(description="Club id from whoami. Only needed when the member belongs to several clubs."),
]


@contextmanager
def _session() -> Generator[XplorClient]:
    access_token = get_access_token()
    user_id = access_token.subject if access_token else None
    tokens = load(user_id) if user_id else None
    if tokens is None:
        raise ToolError("Not logged in. Disconnect and reconnect this server to log in.")
    with XplorClient(device_id=device_id(), renew=renew) as client:
        client.load_tokens(tokens)
        try:
            yield client
        except XplorError as e:
            raise ToolError(str(e)) from e


def _clubs(me: dict[str, Any]) -> list[dict[str, str]]:
    return [{"id": account["id"], "name": account["club"]["name"]} for account in me["accounts"]]


def _account_id(client: XplorClient, club_id: str | None) -> str:
    clubs = _clubs(client.me())
    if not clubs:
        raise ToolError("This Xplor account is not linked to any club.")
    if club_id is None and len(clubs) == 1:
        return clubs[0]["id"]
    if any(club["id"] == club_id for club in clubs):
        return str(club_id)
    choices = ", ".join(f"{club['name']} (club_id={club['id']})" for club in clubs)
    problem = "Several clubs on this account" if club_id is None else "Unknown club_id"
    raise ToolError(f"{problem}. Choose one of: {choices}")


def _check_bookable(slot: Slot) -> None:
    if slot.bookable:
        return
    if slot.cancellable:
        raise ToolError(f"Already booked: {slot.activity}, {slot.start}.")
    raise ToolError(
        f"{slot.activity}, {slot.start} can't be booked: it is full, or booking is closed. "
        "Nothing was booked."
    )


def _today() -> date:
    return datetime.now(TIMEZONE).date()


def _local_start(slot: Slot) -> datetime:
    """Start of a class on the club's clock; a time without an offset already is."""
    start = datetime.fromisoformat(slot.start)
    return start.astimezone(TIMEZONE) if start.tzinfo else start


def _find_class(slots: list[Slot], activity: str, day: date, time: str) -> Slot:
    wanted = activity.casefold().strip()
    same_day = [slot for slot in slots if _local_start(slot).date() == day]
    at_time = [slot for slot in same_day if f"{_local_start(slot):%H:%M}" == time]
    matches = [slot for slot in at_time if slot.activity.casefold().strip() == wanted] or [
        slot for slot in at_time if wanted in slot.activity.casefold()
    ]
    if len(matches) == 1:
        return matches[0]
    problem = "Several classes match" if matches else "No class matches"
    choices = ", ".join(
        f"{_local_start(slot):%H:%M} {slot.activity} ({slot.location})"
        for slot in matches or same_day
    )
    raise ToolError(
        f"{problem} {activity!r} on {day} at {time}. Nothing was booked. "
        f"Classes: {choices or 'none that day'}"
    )


def _compact(value: Any) -> Any:
    """Drop null and empty fields, which only cost the assistant context."""
    if isinstance(value, dict):
        items = ((key, _compact(item)) for key, item in value.items())
        return {key: item for key, item in items if item not in (None, "", [], {})}
    if isinstance(value, list):
        return [_compact(item) for item in value]
    return value


@mcp.tool(title="Who am I", annotations=READ)
def whoami() -> dict[str, Any]:
    """Return the logged-in member's name and clubs."""
    with _session() as client:
        me = client.me()
        return {"name": f"{me['givenName']} {me['familyName']}", "clubs": _clubs(me)}


@mcp.tool(title="List classes", annotations=READ)
def list_slots(
    from_date: Annotated[date, Field(description="First day, YYYY-MM-DD")],
    to_date: Annotated[
        date | None,
        Field(
            description="Last day included, YYYY-MM-DD, "
            f"at most {MAX_LIST_DAYS} days in all. Without it, 3 days are listed."
        ),
    ] = None,
    activity: Annotated[
        str | None, Field(description="Keep classes whose name contains this text")
    ] = None,
    only_bookable: Annotated[bool, Field(description="Hide classes that can't be booked")] = False,
    club_id: ClubId = None,
) -> list[dict[str, object]]:
    """List class slots from `from_date` to `to_date`, optionally filtered."""
    if to_date is not None and to_date < from_date:
        raise ToolError("to_date is before from_date.")
    if to_date is not None and (to_date - from_date).days >= MAX_LIST_DAYS:
        raise ToolError(f"Ask for {MAX_LIST_DAYS} days at most.")
    with _session() as client:
        slots = client.list_slots(
            _account_id(client, club_id),
            from_date.isoformat(),
            to_date.isoformat() if to_date else None,
        )
    return [
        {
            "id": slot.id,
            "start": slot.start,
            "end": slot.end,
            "activity": slot.activity,
            "location": slot.location,
            "bookable": slot.bookable,
            "cancellable": slot.cancellable,
        }
        for slot in slots
        if (activity is None or activity.casefold() in slot.activity.casefold())
        and (slot.bookable or not only_bookable)
    ]


@mcp.tool(title="List my bookings", annotations=READ)
def upcoming_bookings(
    limit: Annotated[int, Field(ge=1, le=50, description="Maximum number of bookings")] = 10,
    club_id: ClubId = None,
) -> list[dict[str, object]]:
    """List the member's upcoming bookings."""
    with _session() as client:
        return _compact(client.upcoming_bookings(_account_id(client, club_id), page_size=limit))


@mcp.tool(title="Book a class", annotations=BOOK)
def book(slot_id: str, club_id: ClubId = None) -> str:
    """Book a class slot by its id, as returned by list_slots."""
    with _session() as client:
        account_id = _account_id(client, club_id)
        # Only the days one request can cover are checked. A slot missing from the
        # list isn't refused here: Xplor has the last word.
        today = _today()
        last = today + timedelta(days=SLOTS_WINDOW_DAYS - 1)
        for slot in client.list_slots(account_id, today.isoformat(), last.isoformat()):
            if slot.id == slot_id:
                _check_bookable(slot)
        client.book(account_id, slot_id)
    return "booked"


@mcp.tool(title="Book a class by day and time", annotations=BOOK)
def book_class(
    activity: Annotated[str, Field(min_length=1, description="Class name, or part of it")],
    day: Annotated[date, Field(description="YYYY-MM-DD")],
    time: Annotated[
        str,
        Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="Start on the club's clock, HH:MM"),
    ],
    club_id: ClubId = None,
) -> str:
    """Book the one class matching an activity, day and start time.

    Nothing is booked when no class, or more than one, matches.
    """
    with _session() as client:
        account_id = _account_id(client, club_id)
        # Ask for the days around it: near midnight Xplor may file a class under another day.
        around = timedelta(days=1)
        slots = client.list_slots(
            account_id, (day - around).isoformat(), (day + around).isoformat()
        )
        slot = _find_class(slots, activity, day, time)
        _check_bookable(slot)
        client.book(account_id, slot.id)
    return f"booked: {slot.activity}, {_local_start(slot):%Y-%m-%d %H:%M}, {slot.location}"


@mcp.tool(title="Cancel a booking", annotations=CANCEL)
def cancel(slot_id: str, club_id: ClubId = None) -> str:
    """Cancel a previously booked class slot by its id."""
    with _session() as client:
        client.cancel(_account_id(client, club_id), slot_id)
    return "cancelled"


def main() -> None:
    mcp.run(transport="http")


if __name__ == "__main__":
    main()
