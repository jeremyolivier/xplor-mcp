"""Sanity check: reload a saved session and read real data.

Usage: uv run python scripts/check.py <user_id>   (printed by `uv run xplor-login`)
"""

from __future__ import annotations

import json
import sys

from xplor_mcp import XplorClient
from xplor_mcp.store import device_id, load, save


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("Usage: uv run python scripts/check.py <user_id>")
    tokens = load(sys.argv[1])
    if tokens is None:
        raise SystemExit("No saved session for this user — run `uv run xplor-login` first.")

    with XplorClient(device_id=device_id()) as client:
        client.load_tokens(tokens)

        me = client.me()
        save(client.tokens)  # keep a token pair refreshed by the call above
        print(f"Logged in as: {me['givenName']} {me['familyName']} <{me['email']}>")

        account = me["accounts"][0]
        print(f"Club: {account['club']['name']} (user_account_id={account['id']})")

        bookings = client.upcoming_bookings(account["id"])
        print(f"Upcoming bookings: {len(bookings)}")
        print(json.dumps(bookings, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
