"""Consistent copy of the database, safe to run while the server is writing."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from xplor_mcp import store

KEEP = 14


def backup(keep: int = KEEP) -> Path:
    """Copy the database to `backups/`, keep the newest `keep` copies."""
    if not store.DB_PATH.exists():
        raise SystemExit(f"No database at {store.DB_PATH}")
    folder = store.CONFIG_DIR / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    target = folder / f"xplor-mcp-{datetime.now(UTC):%Y%m%dT%H%M%S%fZ}.db"
    # Created private first: the copy holds the members' Xplor tokens.
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with (
        closing(sqlite3.connect(store.DB_PATH)) as source,
        closing(sqlite3.connect(target)) as copy,
    ):
        source.backup(copy)
    for old in sorted(folder.glob("xplor-mcp-*.db"))[:-keep]:
        old.unlink()
    return target


def main() -> None:
    print(f"Saved {backup()}")


if __name__ == "__main__":
    main()
