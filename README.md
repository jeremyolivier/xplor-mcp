# xplor-mcp

Unofficial MCP server (and Python client) for the Xplor Active API — the
platform behind the booking app used by CrossFit Valence and other gyms
running on the same system. Each member authenticates with their **own**
Xplor account; nothing here is tied to a specific club or person.

Not affiliated with or endorsed by Xplor. Use at your own risk.

## Connect your gym account to Claude (or any MCP client)

A hosted instance is already running — no setup needed:

```
https://xplor-mcp.tail4724e6.ts.net/mcp
```

**In Claude.ai / Claude Desktop**: Settings → Connectors → Add custom
connector → paste the URL above → you'll land on a login page: enter your
email, then the one-time code Xplor sends you. That's it.

Any other client that supports remote MCP servers (Streamable HTTP + OAuth
2.1) should work the same way — paste the URL, log in with your own Xplor
email and code.

You authenticate with your **own** Xplor credentials — no one else can see
your bookings or act on your account, and I (the person running this
server) never see your password, only Xplor's own one-time login code
exchange.

The login page names the app asking for access and the site you will be sent to.
Only continue if you started the connection yourself.

### Available tools

| Tool | What it does |
|---|---|
| `whoami()` | Your name and clubs |
| `list_slots(from_date, to_date?, activity?, only_bookable?)` | Classes from `from_date` to `to_date` included (`YYYY-MM-DD`), 92 days at most, optionally filtered. Without `to_date`: 3 days |
| `upcoming_bookings(limit?)` | Your upcoming bookings (10 by default, 50 at most) |
| `book(slot_id)` | Book a class (id from `list_slots`); refused with a reason if it is full, closed or already booked (checked for the next 15 days, today included; beyond that, Xplor decides) |
| `book_class(activity, day, time)` | Book without looking up the id: `hyrox`, `2026-10-21`, `18:00`. Books only if exactly one class matches |
| `cancel(slot_id)` | Cancel a booked class |

If you belong to several clubs, every tool except `whoami` also takes a
`club_id`, listed by `whoami`. Tools declare whether they only read data or
change your bookings, so clients can ask for confirmation.

## Use the Python client directly, without MCP

```bash
uv sync
uv run xplor-login   # prompts for email, then the one-time code
```

```python
from xplor_mcp import XplorClient
from xplor_mcp.store import device_id, load

# user_id is printed by `uv run xplor-login`, or TokenSet.user_id after login
tokens = load(user_id)
client = XplorClient(device_id=device_id())
client.load_tokens(tokens)

me = client.me()
account_id = me["accounts"][0]["id"]
slots = client.list_slots(account_id, from_date="2026-10-20")
```

Tokens are stored in a local SQLite database at `~/.xplor-mcp/xplor-mcp.db`
(never in this repo), keyed by Xplor user id, and reused automatically.

## Run your own server

Units for a sandboxed, unprivileged systemd service with daily backups are in
[`deploy/`](deploy/README.md). Settings:

| Variable | Default | Use |
|---|---|---|
| `XPLOR_MCP_BASE_URL` | `http://127.0.0.1:8000` | Public address of the server |
| `XPLOR_MCP_TIMEZONE` | `Europe/Paris` | Clock used by `book_class` |
| `XPLOR_MCP_DATA_DIR` | `~/.xplor-mcp` | Where the database is stored |

`GET /healthz` answers `ok` while the server is up.

## Dev

```bash
uv run ruff check .
uv run ruff format .
uv run ty check
uv run pytest
```

Tests run against an in-memory fake of the Xplor API (`tests/fake_xplor.py`), so
they need neither network access nor an account. CI runs the same four commands.
