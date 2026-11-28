"""SQLite state: runs, approvals, payments and seen documents."""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    doc_path    TEXT,
    doc_sha256  TEXT,
    kind        TEXT,
    stage       TEXT,
    status      TEXT NOT NULL,
    reason      TEXT,
    started_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id          TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    tool        TEXT NOT NULL,
    digest      TEXT NOT NULL,
    display     TEXT NOT NULL,
    args_json   TEXT,
    why         TEXT NOT NULL,
    status      TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    decided_at  TEXT,
    decided_by  TEXT,
    token       TEXT,
    used_at     TEXT
);
CREATE INDEX IF NOT EXISTS approvals_digest ON approvals (digest, status);
CREATE TABLE IF NOT EXISTS payments (
    id            TEXT PRIMARY KEY,
    run_id        TEXT NOT NULL,
    tool          TEXT NOT NULL,
    amount_pence  INTEGER NOT NULL,
    currency      TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS paused (
    sha256        TEXT PRIMARY KEY,
    path          TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    attempts      INTEGER NOT NULL,
    next_at       TEXT,
    status        TEXT NOT NULL,
    error         TEXT
);
CREATE TABLE IF NOT EXISTS documents (
    sha256        TEXT PRIMARY KEY,
    path          TEXT NOT NULL,
    first_run_id  TEXT NOT NULL,
    seen_at       TEXT NOT NULL
);
"""


def connect(path: Path) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(approvals)")}
    if "args_json" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN args_json TEXT")
    if "process_id" not in {row[1] for row in conn.execute("PRAGMA table_info(runs)")}:
        conn.execute("ALTER TABLE runs ADD COLUMN process_id TEXT")


def db_path(home: Path) -> Path:
    return Path(home) / "data" / "hearth.db"
