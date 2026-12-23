"""In-memory stand-in for the Xplor API, plugged in through httpx2.MockTransport.

Response shapes only cover the fields the client reads.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any
from urllib.parse import unquote

import httpx2

GOOD_CODE = "ABC123"


def slot(
    slot_id: str, day: str, activity: str, bookable: bool = True, booked: bool = False
) -> dict[str, Any]:
    return {
        "id": slot_id,
        "startDate": f"{day}T18:00:00Z",
        "endDate": f"{day}T19:00:00Z",
        "activity": {"name": activity},
        "locationName": "Main room",
        "bookable": bookable,
        "cancellable": booked,
    }


class FakeXplor:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.windows: list[tuple[str, str]] = []
        self.emails: list[str] = []
        self.refreshes = 0
        self.expires_in = 3600
        self.valid_refresh_token = "refresh-0"
        self.accounts = [{"id": "acc-1", "club": {"name": "Demo Gym"}}]
        self.slots = [
            slot("a/1+=", "2026-10-20", "WOD"),
            slot("b/2+=", "2026-10-21", "Hyrox"),
            slot("c/3+=", "2026-10-22", "WOD", bookable=False, booked=True),
        ]
        self.bookings: list[dict[str, Any]] = [
            {"id": "c/3+=", "startDate": "2026-10-22T18:00:00Z", "note": None, "guests": []}
        ]

    @property
    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def _tokens(self) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "access_token": f"access-{self.refreshes}",
                "refresh_token": self.valid_refresh_token,
                "user_id": "user-1",
                "expires_in": self.expires_in,
            },
        )

    def _slots(self, params: httpx2.QueryParams) -> httpx2.Response:
        """Like Xplor: three days unless `to` is given, and never more than 15 days apart."""
        first = date.fromisoformat(params["from"])
        last = date.fromisoformat(params.get("to") or f"{first + timedelta(days=2)}")
        if not 0 <= (last - first).days <= 15:
            return httpx2.Response(400, json={"errorKey": "validation_error"})
        self.windows.append((f"{first}", f"{last}"))
        items = [s for s in self.slots if f"{first}" <= s["startDate"][:10] <= f"{last}"]
        return httpx2.Response(
            200,
            json={
                "items": items,
                "from": f"{first}",
                "to": f"{last}",
                "nextPage": f"/slots?from={last + timedelta(days=1)}",
            },
        )

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = unquote(request.url.raw_path.decode().split("?")[0])
        self.calls.append((request.method, path))
        body = json.loads(request.content) if request.content else {}

        if path == "/members/v2/auth/identity_requests":
            self.emails.append(body["email"])
            return httpx2.Response(200, json={"id": "req-1", "secret": "s3cret"})
        if path == "/members/v2/auth/identity_requests/req-1/confirm":
            if body["code"] != GOOD_CODE:
                return httpx2.Response(400, json={"message": "invalid code"})
            return httpx2.Response(200, json={"token": "identity"})
        if path == "/members/v2/auth/token":
            if body["grant_type"] == "refresh_token":
                if body["refresh_token"] != self.valid_refresh_token:
                    return httpx2.Response(400, json={"message": "invalid refresh token"})
                self.refreshes += 1
                self.valid_refresh_token = f"refresh-{self.refreshes}"
            return self._tokens()

        if not request.headers.get("authorization", "").startswith("Bearer access-"):
            return httpx2.Response(401, json={"message": "unauthorized"})
        if path == "/members/v2/me":
            return httpx2.Response(
                200,
                json={
                    "givenName": "Alex",
                    "familyName": "Demo",
                    "email": "alex@example.com",
                    "accounts": self.accounts,
                },
            )
        if path.endswith("/bookings/upcoming"):
            size = int(request.url.params["pageSize"])
            return httpx2.Response(200, json={"items": self.bookings[:size]})
        if path.endswith("/bookings/slots"):
            return self._slots(request.url.params)
        if path.endswith(("/book", "/cancel")):
            return httpx2.Response(204)
        return httpx2.Response(404, json={"message": "not found"})
