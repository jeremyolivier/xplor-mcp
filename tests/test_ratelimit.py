from __future__ import annotations

import pytest

from xplor_mcp import ratelimit


def test_window_slides(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 0.0
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: now)
    limiter = ratelimit.RateLimiter(limit=2, window=10)
    assert [limiter.allow("a") for _ in range(3)] == [True, True, False]
    assert limiter.allow("b")
    now = 10.0
    assert limiter.allow("a")
