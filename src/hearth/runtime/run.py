"""A run: one trigger, one trace, one row in the runs table.

RunContext.emit is the only way anything gets recorded. It redacts secrets,
writes the hash-chained audit line first (and raises if it cannot), then tells
the bus.
"""

from __future__ import annotations

import sqlite3
from enum import StrEnum
from pathlib import Path
from typing import Any

from hearth.audit.chain import Anchor, AuditWriter
from hearth.clock import Clock, iso, utcnow
from hearth.jsonutil import to_jsonable
from hearth.policy.limits import RunBudget
from hearth.runtime.events import Actor, Event, EventBus
from hearth.runtime.killswitch import KillSwitch
from hearth.runtime.redact import SecretVault


class RunStatus(StrEnum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    AWAITING_ANSWER = "awaiting_answer"
    DONE = "done"
    NEEDS_HUMAN = "needs_human"
    FAILED = "failed"
    KILLED = "killed"


class Stage(StrEnum):
    INTAKE = "intake"
    EXTRACT = "extract"
    VALIDATE = "validate"
    PLAN = "plan"
    VERIFY = "verify"
    REPORT = "report"


class RunStore:
    def __init__(
        self, conn: sqlite3.Connection, now: Clock = utcnow, process_id: str | None = None
    ):
        self._conn = conn
        self._now = now
        self.process_id = process_id  # runtime/liveness.py: who owns the runs started here

    def create(
        self, run_id: str, doc_path: str | None, doc_sha256: str | None, kind: str | None
    ) -> None:
        ts = iso(self._now())
        self._conn.execute(
            "INSERT INTO runs (id, doc_path, doc_sha256, kind, stage, status, started_at,"
            " updated_at, process_id) VALUES (?, ?, ?, ?, NULL, ?, ?, ?, ?)",
            (run_id, doc_path, doc_sha256, kind, RunStatus.RUNNING, ts, ts, self.process_id),
        )

    def update(
        self,
        run_id: str,
        *,
        stage: str | None = None,
        status: str | None = None,
        reason: str | None = None,
    ) -> None:
        sets, params = ["updated_at = ?"], [iso(self._now())]
        for col, val in (("stage", stage), ("status", status), ("reason", reason)):
            if val is not None:
                sets.append(f"{col} = ?")
                params.append(str(val))
        self._conn.execute(f"UPDATE runs SET {', '.join(sets)} WHERE id = ?", (*params, run_id))

    def get(self, run_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(r) for r in rows]


class RunContext:
    def __init__(
        self,
        *,
        run_id: str,
        traces_dir: Path,
        store: RunStore,
        bus: EventBus,
        vault: SecretVault,
        kill: KillSwitch,
        budget: RunBudget,
        scope: frozenset[str],
        now: Clock = utcnow,
        audit_key: bytes | None = None,
        anchor: Anchor | None = None,
    ):
        self.run_id = run_id
        self.trace_path = Path(traces_dir) / f"{run_id}.jsonl"
        self.audit = AuditWriter(self.trace_path, key=audit_key, anchor=anchor)
        self.store = store
        self.bus = bus
        self.vault = vault
        self.kill = kill
        self.budget = budget
        self.scope = scope
        self.untrusted: list[str] = []
        self.untrusted_tokens: list[str] = []  # short codes from it (dlp.scan's tokens)
        self.artifacts: dict[str, Any] = {}
        self.status = RunStatus.RUNNING
        self._now = now

    def emit(self, type: str, actor: str = Actor.CODE, **data: Any) -> Event:
        record = {
            "ts": iso(self._now()),
            "run_id": self.run_id,
            "type": type,
            "actor": actor,
            "data": self.vault.redact(to_jsonable(data)),
        }
        stored = self.audit.append(record)
        event = Event.from_record(stored)
        self.bus.publish(event)
        return event

    def add_secret(self, value: str, label: str) -> None:
        if self.vault.add(value, label):
            self.emit("secret_registered", label=label)

    def add_untrusted(self, text: str) -> None:
        if text and text.strip():
            self.untrusted.append(text)

    def add_untrusted_token(self, token: str) -> None:
        if token and token not in self.untrusted_tokens:
            self.untrusted_tokens.append(token)

    def set_stage(self, stage: Stage) -> None:
        self.store.update(self.run_id, stage=stage)
        self.emit("stage", stage=stage)

    def finish(self, status: RunStatus, reason: str = "") -> None:
        self.status = status
        reason = self.vault.redact(reason)  # the stored reason is shown and exported too
        self.store.update(self.run_id, status=status, reason=reason)
        self.emit(
            "run_finished",
            status=status,
            reason=reason,
            tool_calls=self.budget.tool_calls,
            llm_calls=self.budget.llm_calls,
            tokens=self.budget.tokens,
        )
