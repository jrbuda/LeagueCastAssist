"""SQLite storage for the hub. Later issues add their tables to ``SCHEMA``."""

from __future__ import annotations

import os
import sqlite3
import threading

SCHEMA_VERSION = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Tier mapping (contract §4.3).
CREATE TABLE IF NOT EXISTS role_tiers (
    role_id    TEXT PRIMARY KEY,
    tier       TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS user_tiers (
    user_id    TEXT PRIMARY KEY,
    tier       TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

-- /hub/auth/start until Discord calls back (10 min).
CREATE TABLE IF NOT EXISTS auth_pending (
    state          TEXT PRIMARY KEY,
    redirect_port  INTEGER NOT NULL,
    code_challenge TEXT NOT NULL,
    lca_state      TEXT NOT NULL,
    expires_at     INTEGER NOT NULL
);

-- One-time auth codes for LCA, stored as SHA-256 (60 s, single use).
CREATE TABLE IF NOT EXISTS auth_codes (
    code_hash      TEXT PRIMARY KEY,
    user_id        TEXT NOT NULL,
    user_name      TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    expires_at     INTEGER NOT NULL,
    used_at        INTEGER
);

-- Refresh tokens, stored as SHA-256 (contract §3.4).
CREATE TABLE IF NOT EXISTS refresh_tokens (
    token_hash TEXT PRIMARY KEY,
    family_id  TEXT NOT NULL,
    user_id    TEXT NOT NULL,
    user_name  TEXT NOT NULL,
    issued_at  INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    rotated_at INTEGER,
    revoked_at INTEGER
);

CREATE INDEX IF NOT EXISTS refresh_tokens_family ON refresh_tokens(family_id);

-- POV nodes offered as pov-node:<name> (filled from the orchestrator, contract §5.3).
CREATE TABLE IF NOT EXISTS nodes (
    name       TEXT PRIMARY KEY,
    available  INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

-- Claims (contract §6). Live while ended_at IS NULL and now < renewed_at + 90.
CREATE TABLE IF NOT EXISTS claims (
    id          TEXT PRIMARY KEY,
    user_id     TEXT NOT NULL,
    name        TEXT NOT NULL,
    channel     TEXT NOT NULL,
    via         TEXT NOT NULL,
    created_at  INTEGER NOT NULL,
    renewed_at  INTEGER NOT NULL,
    renew_count INTEGER NOT NULL DEFAULT 0,
    ended_at    INTEGER,
    end_reason  TEXT
);

CREATE INDEX IF NOT EXISTS claims_open ON claims(ended_at);

CREATE TABLE IF NOT EXISTS claim_resources (
    claim_id TEXT NOT NULL REFERENCES claims(id),
    resource TEXT NOT NULL,
    PRIMARY KEY (claim_id, resource)
);

CREATE INDEX IF NOT EXISTS claim_resources_resource ON claim_resources(resource);

-- Service credentials for the web panels (contract §8).
CREATE TABLE IF NOT EXISTS services (
    id            TEXT PRIMARY KEY,
    secret_sha256 TEXT NOT NULL,
    created_at    INTEGER NOT NULL,
    disabled_at   INTEGER
);
"""


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self.lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(SCHEMA_VERSION),),
        )
        self._conn = conn

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("database is not open")
        return self._conn

    def close(self) -> None:
        # Take the lock so a query still running in another thread (the resource
        # feed, a request) finishes first; closing under it can crash SQLite.
        with self.lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
