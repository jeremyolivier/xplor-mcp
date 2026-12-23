"""Local persistence: members' Xplor tokens, OAuth clients and OAuth tokens.

Backed by a single SQLite database (stdlib, no extra dependency) instead of
one JSON file per member, mainly for atomic writes — a `.write_text()` killed
mid-way corrupts a JSON file, SQLite's transactions don't have that failure
mode.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from collections.abc import Generator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from fastmcp.server.auth.auth import OAuthClientInformationFull

from xplor_mcp.client import TokenSet

CONFIG_DIR = Path(os.environ.get("XPLOR_MCP_DATA_DIR") or Path.home() / ".xplor-mcp")
DB_PATH = CONFIG_DIR / "xplor-mcp.db"
DEVICE_ID_PATH = CONFIG_DIR / "device_id"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    access_token TEXT NOT NULL,
    refresh_token TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS clients (
    client_id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('access', 'refresh')),
    grant_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    scopes TEXT NOT NULL,
    subject TEXT,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS oauth_tokens_grant ON oauth_tokens (grant_id);
"""

TokenKind = Literal["access", "refresh"]


@dataclass(slots=True)
class OAuthGrant:
    """What an OAuth token we issued gives access to."""

    grant_id: str  # shared by every token descending from one login
    client_id: str
    scopes: list[str]
    subject: str | None
    expires_at: int


@contextmanager
def _database() -> Generator[sqlite3.Connection]:
    """Open the database, commit on success and always close it."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(_SCHEMA)
    try:
        os.chmod(DB_PATH, 0o600)  # no-op on Windows, meaningful on POSIX
    except OSError:
        pass
    with closing(conn), conn:
        yield conn


def save(tokens: TokenSet) -> None:
    """Upsert a member's token pair, keyed by their Xplor user id."""
    with _database() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, access_token, refresh_token, expires_at)
            VALUES (:user_id, :access_token, :refresh_token, :expires_at)
            ON CONFLICT(user_id) DO UPDATE SET
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                expires_at = excluded.expires_at
            """,
            asdict(tokens),
        )


def load(user_id: str) -> TokenSet | None:
    """Read a previously saved token pair for this Xplor user id, or None."""
    with _database() as conn:
        row = conn.execute(
            "SELECT access_token, refresh_token, expires_at FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
    if row is None:
        return None
    access_token, refresh_token, expires_at = row
    return TokenSet(
        access_token=access_token,
        refresh_token=refresh_token,
        user_id=user_id,
        expires_at=expires_at,
    )


def clear(user_id: str) -> None:
    """Delete a member's saved token pair, e.g. to force a fresh login."""
    with _database() as conn:
        conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))


def save_client(client: OAuthClientInformationFull) -> None:
    """Upsert a single DCR-registered client."""
    with _database() as conn:
        conn.execute(
            """
            INSERT INTO clients (client_id, data) VALUES (?, ?)
            ON CONFLICT(client_id) DO UPDATE SET data = excluded.data
            """,
            (client.client_id, client.model_dump_json()),
        )


def load_clients() -> dict[str, OAuthClientInformationFull]:
    """Read all previously registered DCR clients, keyed by client id."""
    with _database() as conn:
        rows = conn.execute("SELECT client_id, data FROM clients").fetchall()
    return {
        client_id: OAuthClientInformationFull.model_validate_json(data) for client_id, data in rows
    }


def _hash(token: str) -> str:
    # Tokens are 256-bit random strings, so a plain fast hash is enough.
    return hashlib.sha256(token.encode()).hexdigest()


def save_oauth_token(token: str, kind: TokenKind, grant: OAuthGrant) -> None:
    """Store a hash of a token we issued, and drop the expired ones."""
    with _database() as conn:
        conn.execute("DELETE FROM oauth_tokens WHERE expires_at < ?", (int(time.time()),))
        conn.execute(
            """
            INSERT INTO oauth_tokens
                (token_hash, kind, grant_id, client_id, scopes, subject, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _hash(token),
                kind,
                grant.grant_id,
                grant.client_id,
                json.dumps(grant.scopes),
                grant.subject,
                grant.expires_at,
            ),
        )


def load_oauth_token(token: str, kind: TokenKind) -> OAuthGrant | None:
    """Return what an unexpired token gives access to, or None."""
    with _database() as conn:
        row = conn.execute(
            """
            SELECT grant_id, client_id, scopes, subject, expires_at FROM oauth_tokens
            WHERE token_hash = ? AND kind = ? AND expires_at >= ?
            """,
            (_hash(token), kind, int(time.time())),
        ).fetchone()
    if row is None:
        return None
    grant_id, client_id, scopes, subject, expires_at = row
    return OAuthGrant(grant_id, client_id, json.loads(scopes), subject, expires_at)


def consume_oauth_token(token: str) -> bool:
    """Delete a token; False if it was already gone (used twice, or revoked)."""
    with _database() as conn:
        cursor = conn.execute("DELETE FROM oauth_tokens WHERE token_hash = ?", (_hash(token),))
        return cursor.rowcount == 1


def revoke_oauth_grant(token: str) -> None:
    """Delete a token and every other token descending from the same login."""
    with _database() as conn:
        conn.execute(
            """
            DELETE FROM oauth_tokens
            WHERE grant_id = (SELECT grant_id FROM oauth_tokens WHERE token_hash = ?)
            """,
            (_hash(token),),
        )


def device_id(path: Path = DEVICE_ID_PATH) -> str:
    """Return this installation's device id, generating one on first use."""
    if path.exists():
        return path.read_text().strip()
    path.parent.mkdir(parents=True, exist_ok=True)
    new_id = uuid.uuid4().hex
    path.write_text(new_id)
    return new_id
