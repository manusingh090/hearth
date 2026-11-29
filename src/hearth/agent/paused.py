"""Documents the model could not handle yet: paused, retried on a schedule, then
handed to a person."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth.clock import iso, utcnow
from hearth.ledger import Ledger
from hearth.runtime.services import Services

if TYPE_CHECKING:
    from hearth.agent.runner import RunSummary

log = logging.getLogger(__name__)

RETRY_AFTER_MIN = (5, 15, 60, 240)


class PausedDocuments:
    """Part of Hearth (agent/runner.py)."""

    if TYPE_CHECKING:
        services: Services
        ledger: Ledger

        async def process(self, path: Path, resume: dict[str, Any] | None = None) -> RunSummary: ...

    # --- documents waiting for the model -------------------------------------------------

    def _pause(self, sha: str, path: Path, run_id: str, error: Exception) -> datetime | None:
        """Remember a document the model could not handle now. Returns when it will be
        tried again, or None after the last attempt."""
        conn = self.services.conn
        row = conn.execute("SELECT attempts FROM paused WHERE sha256 = ?", (sha,)).fetchone()
        attempts = (row[0] if row else 0) + 1
        when = (
            utcnow() + timedelta(minutes=RETRY_AFTER_MIN[attempts - 1])
            if attempts <= len(RETRY_AFTER_MIN)
            else None
        )
        conn.execute(
            "INSERT INTO paused (sha256, path, run_id, attempts, next_at, status, error)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(sha256) DO UPDATE SET path = excluded.path,"
            " run_id = excluded.run_id, attempts = excluded.attempts, next_at = excluded.next_at,"
            " status = excluded.status, error = excluded.error",
            (
                sha,
                Path(path).resolve().as_posix(),
                run_id,
                attempts,
                iso(when) if when else None,
                "waiting" if when else "gave_up",
                str(error)[:300],
            ),
        )
        return when

    def _unpause(self, sha: str, run_id: str) -> None:
        conn = self.services.conn
        stale = [
            r[0]
            for r in conn.execute(
                "SELECT id FROM runs WHERE doc_sha256 = ? AND id != ? AND reason LIKE"
                " 'model unavailable%'",
                (sha, run_id),
            )
        ]
        self.ledger.resolve_brief(stale, f"Finished later, by itself, in {run_id}.")
        conn.execute("UPDATE paused SET status = 'done', next_at = NULL WHERE sha256 = ?", (sha,))

    async def retry_paused(self, now: datetime | None = None) -> list[RunSummary]:
        """Try again the documents the model could not handle earlier, once it is their turn."""
        now = now or utcnow()
        rows = self.services.conn.execute(
            "SELECT sha256, path FROM paused WHERE status = 'waiting' AND next_at <= ?"
            " ORDER BY next_at",
            (iso(now),),
        ).fetchall()
        out = []
        for sha, raw in rows:
            if self.services.kill.engaged():
                break
            path = Path(raw)
            if not path.exists():
                self.services.conn.execute(
                    "UPDATE paused SET status = 'gone', next_at = NULL WHERE sha256 = ?", (sha,)
                )
                continue
            out.append(await self.process(path))
        return out
