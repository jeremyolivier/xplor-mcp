from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest

from tests.fake_xplor import FakeXplor
from xplor_mcp import login_pages, server, store
from xplor_mcp.client import XplorClient


@pytest.fixture(autouse=True)
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Never touch the developer's real ~/.xplor-mcp."""
    monkeypatch.setattr(store, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "xplor-mcp.db")
    return tmp_path


@pytest.fixture
def xplor(monkeypatch: pytest.MonkeyPatch) -> FakeXplor:
    """Route every XplorClient built by the server to an in-memory fake."""
    fake = FakeXplor()
    fake_client = partial(XplorClient, transport=fake.transport)
    for module in (login_pages, server):
        monkeypatch.setattr(module, "XplorClient", fake_client)
        monkeypatch.setattr(module, "device_id", lambda: "test-device")
    return fake
