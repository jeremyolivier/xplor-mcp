from __future__ import annotations

import sqlite3
import stat
from contextlib import closing

import pytest

from xplor_mcp import store
from xplor_mcp.backup import backup
from xplor_mcp.client import TokenSet


def test_backup_is_readable_private_and_rotated() -> None:
    store.save(TokenSet("a", "r", "user-1", 1.0))
    copies = [backup(keep=2) for _ in range(3)]
    assert [copy.exists() for copy in copies] == [False, True, True]
    assert stat.S_IMODE(copies[-1].stat().st_mode) == 0o600
    with closing(sqlite3.connect(copies[-1])) as conn:
        assert conn.execute("SELECT user_id FROM users").fetchall() == [("user-1",)]


def test_backup_without_a_database_fails() -> None:
    with pytest.raises(SystemExit):
        backup()
