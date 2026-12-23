"""Give each tool call an Xplor client, and refresh a member's tokens only once.

Tools run in worker threads, so two calls can find the same expired token. Each
would then refresh it, and the slower one could overwrite the newer pair.
"""

from __future__ import annotations

import threading
from collections import defaultdict

from xplor_mcp.client import XplorClient, XplorError
from xplor_mcp.store import load, save

RECONNECT = "Your Xplor session has ended. Disconnect and reconnect this server to log in again."

_locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
_locks_guard = threading.Lock()


def renew(client: XplorClient) -> None:
    """Refresh the client's tokens, or pick up the ones another call just saved."""
    user_id = client.tokens.user_id
    with _locks_guard:
        lock = _locks[user_id]
    with lock:
        latest = load(user_id)
        if latest is None:
            raise XplorError(RECONNECT)
        client.load_tokens(latest)
        if not latest.expired:
            return
        try:
            save(client.refresh())
        except XplorError as e:
            if e.rejected:
                raise XplorError(RECONNECT, status_code=e.status_code) from e
            raise
