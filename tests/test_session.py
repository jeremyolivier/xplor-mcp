from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from tests.fake_xplor import FakeXplor
from xplor_mcp import store
from xplor_mcp.client import TokenSet, XplorClient, XplorError
from xplor_mcp.session import renew


def test_parallel_calls_refresh_only_once() -> None:
    fake = FakeXplor()
    expired = TokenSet("access-0", "refresh-0", "user-1", expires_at=1)
    store.save(expired)

    def call(_: int) -> str:
        with XplorClient("test", transport=fake.transport, renew=renew) as client:
            client.load_tokens(expired)
            client.me()
            return client.tokens.access_token

    with ThreadPoolExecutor(8) as pool:
        used = set(pool.map(call, range(8)))

    assert used == {"access-1"}
    assert fake.refreshes == 1
    saved = store.load("user-1")
    assert saved is not None
    assert saved.refresh_token == "refresh-1"
    assert saved.expires_at > time.time()


def test_a_dead_session_asks_to_reconnect() -> None:
    fake = FakeXplor()
    revoked = TokenSet("access-0", "revoked", "user-1", expires_at=1)
    store.save(revoked)
    with (
        XplorClient("test", transport=fake.transport, renew=renew) as client,
        pytest.raises(XplorError, match="reconnect"),
    ):
        client.load_tokens(revoked)
        client.me()
