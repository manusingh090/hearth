"""Which Hearth process owns which run, and cleaning up after one that died.

Every process that runs the agent (the dashboard, `hearth watch`, `hearth run`, ...)
registers itself and checks in every 20 seconds. Each run records the process that
started it. If a process dies without finishing (a power cut, `taskkill`, a crash), its
runs would stay "running" for ever; instead, any live Hearth process that notices the
owner has stopped checking in marks them failed, "interrupted (process stopped)", and
adds that to the run's own hash-chained trace.

A run is only ever swept when its owner is plainly gone: never one of the sweeper's own
runs, never one whose owner checked in during the last 90 seconds. Runs from before
process tracking (no owner) are swept once they are older than the longest a run may
take (config/limits.toml) plus five minutes.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hearth.audit.chain import Anchor, AuditError, AuditWriter
from hearth.clock import iso, new_id, parse_iso, utcnow

BEAT_EVERY_S = 20
STALE_AFTER_S = 90
INTERRUPTED = "interrupted (process stopped)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS processes (
    id TEXT PRIMARY KEY, pid INTEGER, kind TEXT, started_at TEXT NOT NULL,
    beat_at TEXT NOT NULL, stopped_at TEXT
);
"""


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    if "process_id" not in {r[1] for r in conn.execute("PRAGMA table_info(runs)")}:
        conn.execute("ALTER TABLE runs ADD COLUMN process_id TEXT")


def new_process_id() -> str:
    return new_id("proc")


def register(conn: sqlite3.Connection, process_id: str, kind: str) -> None:
    ensure(conn)
    now = iso(utcnow())
    conn.execute(
        "INSERT OR REPLACE INTO processes (id, pid, kind, started_at, beat_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (process_id, os.getpid(), kind, now, now),
    )


def beat(conn: sqlite3.Connection, process_id: str) -> None:
    conn.execute(
        "UPDATE processes SET beat_at = ? WHERE id = ? AND stopped_at IS NULL",
        (iso(utcnow()), process_id),
    )


def stopped(conn: sqlite3.Connection, process_id: str) -> None:
    conn.execute("UPDATE processes SET stopped_at = ? WHERE id = ?", (iso(utcnow()), process_id))


def running(conn: sqlite3.Connection, now: datetime | None = None) -> list[dict[str, Any]]:
    """Hearth processes still checking in (the dashboard, `hearth watch`, a run)."""
    ensure(conn)
    cutoff = iso((now or utcnow()) - timedelta(seconds=STALE_AFTER_S))
    rows = conn.execute(
        "SELECT id, pid, kind, beat_at FROM processes WHERE stopped_at IS NULL AND beat_at >= ?",
        (cutoff,),
    ).fetchall()
    return [{"id": r[0], "pid": r[1], "kind": r[2], "beat_at": r[3]} for r in rows]


def sweep(
    conn: sqlite3.Connection,
    traces_dir: Path,
    own_process: str | None,
    max_run_seconds: float,
    now: datetime | None = None,
    key: bytes | None = None,
    anchor: Anchor | None = None,
) -> list[dict[str, Any]]:
    """Mark the runs of processes that died as interrupted. Returns the swept runs."""
    ensure(conn)
    now = now or utcnow()
    rows = conn.execute(
        "SELECT r.id, r.doc_path, r.kind, r.started_at, r.process_id, p.beat_at, p.stopped_at"
        " FROM runs r LEFT JOIN processes p ON p.id = r.process_id WHERE r.status = 'running'"
    ).fetchall()
    legacy_cutoff = now - timedelta(seconds=max_run_seconds + 300)
    swept = []
    for run_id, doc_path, kind, started_at, owner, beat_at, stopped_at in rows:
        if owner is not None and owner == own_process:
            continue
        if beat_at is not None:
            dead = stopped_at is not None or parse_iso(beat_at) < now - timedelta(
                seconds=STALE_AFTER_S
            )
        else:  # no owner on record: only once it is far older than any run may take
            dead = parse_iso(started_at) < legacy_cutoff
        if not dead:
            continue
        cur = conn.execute(
            "UPDATE runs SET status = 'failed', reason = ?, updated_at = ?"
            " WHERE id = ? AND status = 'running'",
            (INTERRUPTED, iso(now), run_id),
        )
        if cur.rowcount != 1:
            continue  # someone else swept it a moment ago
        _close_trace(Path(traces_dir) / f"{run_id}.jsonl", run_id, owner, now, key, anchor)
        swept.append({"run_id": run_id, "doc_path": doc_path, "kind": kind})
    return swept


def _close_trace(
    path: Path,
    run_id: str,
    owner: str | None,
    now: datetime,
    key: bytes | None = None,
    anchor: Anchor | None = None,
) -> None:
    if not path.exists():
        return
    try:
        writer = AuditWriter(path, key=key, anchor=anchor)
    except AuditError:  # the crash cut the last line short; the database row says it
        return
    base = {"ts": iso(now), "run_id": run_id, "actor": "code"}
    writer.append(
        base
        | {
            "type": "run_interrupted",
            "data": {"owner_process": owner, "reason": "the process stopped mid-run"},
        }
    )
    writer.append(
        base
        | {
            "type": "run_finished",
            "data": {"status": "failed", "reason": INTERRUPTED},
        }
    )
