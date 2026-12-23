from __future__ import annotations

import stat
from pathlib import Path

from xplor_mcp import store
from xplor_mcp.client import TokenSet


def test_save_load_clear() -> None:
    assert store.load("user-1") is None
    store.save(TokenSet("a", "r", "user-1", 1.0))
    store.save(TokenSet("a2", "r2", "user-1", 2.0))
    assert store.load("user-1") == TokenSet("a2", "r2", "user-1", 2.0)
    store.clear("user-1")
    assert store.load("user-1") is None


def test_database_is_private(data_dir: Path) -> None:
    store.save(TokenSet("a", "r", "user-1", 1.0))
    assert stat.S_IMODE((data_dir / "xplor-mcp.db").stat().st_mode) == 0o600


def test_device_id_is_stable(tmp_path: Path) -> None:
    path = tmp_path / "device_id"
    assert store.device_id(path) == store.device_id(path)
