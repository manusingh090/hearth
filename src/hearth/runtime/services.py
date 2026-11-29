"""Composition root: builds every long-lived service from Settings, in one place."""

from __future__ import annotations

import sqlite3
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hearth.audit.chain import VerifyReport, audit_key, verify_file
from hearth.clock import Clock, iso, new_id, utcnow
from hearth.config import Settings
from hearth.policy.approvals import ApprovalStore
from hearth.policy.autonomy import Autonomy
from hearth.policy.egress import EgressPolicy, GuardedClient
from hearth.policy.engine import PolicyEngine
from hearth.policy.limits import Limits, PaymentGuard, RunBudget
from hearth.runtime import db, liveness
from hearth.runtime.control import ControlLog, control_path, last_actions
from hearth.runtime.events import Actor, EventBus
from hearth.runtime.executor import Executor
from hearth.runtime.killswitch import KillSwitch
from hearth.runtime.redact import SecretVault
from hearth.runtime.run import RunContext, RunStore
from hearth.runtime.tripwires import TripwireConfig, Tripwires
from hearth.tools.base import ToolSpec

AUDIT_HEADS = """
CREATE TABLE IF NOT EXISTS audit_heads (
    name TEXT PRIMARY KEY, events INTEGER NOT NULL, head TEXT NOT NULL
);
"""


def active_rules(conn: sqlite3.Connection) -> list[str]:
    try:
        return [r[0] for r in conn.execute("SELECT id FROM rules WHERE status = 'active'")]
    except sqlite3.OperationalError:  # no rules table yet: no rules
        return []


def suspend_rules(conn: sqlite3.Connection, by: str, when: datetime) -> list[str]:
    """Pause every standing rule. Done here, in SQL, so it happens whoever pulls the kill
    switch (the dashboard, `hearth kill` in a terminal, a tripwire). Resuming does not turn
    them back on: a person re-enables each one, as after a spending limit."""
    ids = active_rules(conn)
    if ids:
        conn.execute(
            "UPDATE rules SET status = 'suspended', status_at = ?, status_by = ?"
            " WHERE status = 'active'",
            (iso(when), by),
        )
    return ids


@dataclass
class Services:
    settings: Settings
    conn: sqlite3.Connection
    bus: EventBus
    vault: SecretVault
    kill: KillSwitch
    limits: Limits
    approvals: ApprovalStore
    payments: PaymentGuard
    policy: PolicyEngine
    egress: EgressPolicy
    runs: RunStore
    executor: Executor
    now: Clock = utcnow
    control: ControlLog | None = None
    tripwires: Tripwires | None = None
    autonomy: Autonomy | None = None
    process_id: str | None = None
    audit_key: bytes | None = None  # seals every trail line (audit/chain.py)

    @classmethod
    def build(
        cls,
        settings: Settings,
        tools: Iterable[ToolSpec] = (),
        db_file: Path | None = None,
        now: Clock = utcnow,
    ) -> Services:
        conn = db.connect(db_file or db.db_path(settings.state_dir))
        limits_file = settings.config_dir / "limits.toml"
        limits = Limits.from_toml(limits_file) if limits_file.exists() else Limits()
        wires = (
            TripwireConfig.from_dict(
                tomllib.loads(limits_file.read_text(encoding="utf-8")).get("tripwires", {})
            )
            if limits_file.exists()
            else TripwireConfig()
        )
        egress_file = settings.config_dir / "egress.toml"
        egress = (
            EgressPolicy.from_toml(egress_file, settings.sandbox_port)
            if egress_file.exists()
            else EgressPolicy([])
        )

        vault = SecretVault()
        vault.add(settings.llm_api_key, "llm_api_key")
        vault.add(settings.approval_secret, "approval_secret")
        vault.add(settings.imap_password, "mail_password")
        vault.add(settings.smtp_password, "mail_password")

        approvals = ApprovalStore(
            conn,
            settings.approval_secret,
            ttl=timedelta(minutes=limits.approval_ttl_minutes),
            now=now,
        )
        payments = PaymentGuard(conn, limits)
        policy = PolicyEngine(approvals, payments, now=now)
        process_id = liveness.new_process_id()
        key = audit_key(settings.approval_secret)
        conn.executescript(AUDIT_HEADS)
        kill = KillSwitch(settings.home)
        kill.on_trip(lambda info: approvals.void_open(f"kill switch: {info.get('reason', '')}"))
        kill.on_trip(lambda info: suspend_rules(conn, f"kill:{info.get('by', 'unknown')}", now()))
        svc = cls(
            settings=settings,
            conn=conn,
            bus=EventBus(),
            vault=vault,
            kill=kill,
            limits=limits,
            approvals=approvals,
            payments=payments,
            policy=policy,
            egress=egress,
            runs=RunStore(conn, now=now, process_id=process_id),
            executor=Executor(tools, policy),
            now=now,
            process_id=process_id,
            audit_key=key,
        )
        svc.control = ControlLog(
            control_path(settings), settings.traces_dir, key=key, anchor=svc.anchor
        )
        svc.tripwires = Tripwires(wires, conn, svc.stop)
        svc.autonomy = Autonomy.load(settings.config_dir / "autonomy.toml")
        svc.executor.tripwires = svc.tripwires
        return svc

    # --- the kill switch, with a record of who pulled it and what it stopped ---------

    def stop(self, reason: str, by: str) -> dict[str, Any]:
        """Pull the kill switch and write the control record (see runtime/control.py)."""
        if self.kill.engaged():
            return self.kill.info() or {}
        voided = [
            r[0]
            for r in self.conn.execute(
                "SELECT id FROM approvals WHERE status IN ('pending', 'approved')"
                " AND used_at IS NULL"
            )
        ]
        self.sweep()  # runs of a process that died are not "in progress"
        running = [r[0] for r in self.conn.execute("SELECT id FROM runs WHERE status = 'running'")]
        rules = active_rules(self.conn)
        info = self.kill.engage(reason, by=by)
        if self.control is not None:
            self.control.append(
                "kill_engaged",
                by,
                info["reason"],
                kill_ts=info["ts"],
                runs_in_progress=running,
                approvals_voided=voided,
                rules_paused=rules,
                last_actions=last_actions(self.settings.traces_dir),
            )
        return info

    def sweep(self) -> list[dict[str, Any]]:
        """Close the runs of Hearth processes that died mid-run (runtime/liveness.py)."""
        return liveness.sweep(
            self.conn,
            self.settings.traces_dir,
            self.process_id,
            self.limits.max_seconds,
            key=self.audit_key,
            anchor=self.anchor,
        )

    # --- the audit trail's anchors, and checking a trail ------------------------------

    def anchor(self, name: str, events: int, head: str) -> None:
        """Record a trail's event count and last hash (called after every line)."""
        self.conn.execute(
            "INSERT INTO audit_heads (name, events, head) VALUES (?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET events = excluded.events, head = excluded.head",
            (name, events, head),
        )

    def expected_head(self, name: str) -> tuple[int, str] | None:
        row = self.conn.execute(
            "SELECT events, head FROM audit_heads WHERE name = ?", (name,)
        ).fetchone()
        return (int(row[0]), str(row[1])) if row else None

    def missing_trails(self) -> list[tuple[str, int]]:
        """Trails the database recorded whose file is gone: (name, events recorded)."""
        control = control_path(self.settings)
        out = []
        for name, events in self.conn.execute("SELECT name, events FROM audit_heads"):
            where = control if name == control.name else self.settings.traces_dir / name
            if not where.exists():
                out.append((str(name), int(events)))
        return sorted(out)

    def verify_trace(self, path: Path) -> VerifyReport:
        """Check a trail as fully as this Hearth can.

        Its own trails (the run is in its database, or the trail is anchored there, or it is
        this Hearth's control log): chain, seal, database anchor and ending. A trail made by
        another Hearth, such as a committed log from another clone: chain and ending only,
        since its seal was made with that Hearth's secret; the report says so."""
        path = Path(path)
        is_run = path.name.startswith("run_")
        own_dirs = {
            self.settings.traces_dir.resolve(),
            control_path(self.settings).parent.resolve(),
        }
        in_own_dir = path.resolve().parent in own_dirs
        expected = self.expected_head(path.name) if in_own_dir else None
        row = self.runs.get(path.stem) if (in_own_dir and is_run) else None
        is_control = path.resolve() == control_path(self.settings).resolve()
        if expected is None and row is None and not is_control:
            if self.audit_key is not None and in_own_dir:
                mine = verify_file(path, key=self.audit_key)
                if mine.ok and mine.seal == "verified":  # ours, but its record is gone
                    return replace(
                        mine, ok=False, error="sealed by this Hearth, but missing from its database"
                    )
            return verify_file(path, require_end=is_run)
        require_end = is_run and (row is None or row["status"] != "running")
        report = verify_file(path, key=self.audit_key, expected=expected, require_end=require_end)
        if report.ok and report.seal == "verified" and expected is None:
            return replace(
                report, ok=False, error="sealed by this Hearth, but missing from its database"
            )
        return report

    def resume(self, reason: str, by: str) -> bool:
        """Clear the kill switch. Only a person does this, and must say why."""
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("say why it is safe to resume (--reason)")
        was = self.kill.info() or {}
        cleared = self.kill.clear()
        if cleared and self.control is not None:
            self.control.append(
                "kill_cleared",
                by,
                reason[:300],
                kill_ts=was.get("ts"),
                kill_reason=was.get("reason"),
                kill_by=was.get("by"),
                stopped_in_ms=was.get("stopped_in_ms"),
            )
        return cleared

    def register_tools(self, tools: Iterable[ToolSpec]) -> None:
        """Tools need the services to exist first, so they are registered after build()."""
        self.executor = Executor(list(tools), self.policy, self.executor.backoff_s)
        self.executor.tripwires = self.tripwires

    def start_run(
        self,
        scope: Iterable[str],
        doc_path: str | None = None,
        doc_sha256: str | None = None,
        kind: str | None = None,
    ) -> RunContext:
        run_id = new_id("run", self.now())
        self.runs.create(run_id, doc_path, doc_sha256, kind)
        ctx = RunContext(
            run_id=run_id,
            traces_dir=self.settings.traces_dir,
            store=self.runs,
            bus=self.bus,
            vault=self.vault.child(),
            kill=self.kill,
            budget=RunBudget(self.limits),
            scope=frozenset(scope),
            now=self.now,
            audit_key=self.audit_key,
            anchor=self.anchor,
        )
        ctx.emit(
            "run_started",
            doc_path=doc_path,
            doc_sha256=doc_sha256,
            kind=kind,
            scope=sorted(ctx.scope),
            llm_mode=self.settings.llm_mode,
        )
        return ctx

    def http_client(self, ctx: RunContext, timeout: float = 10.0) -> GuardedClient:
        def on_blocked(url: str, reason: str) -> None:
            ctx.emit("egress_blocked", Actor.POLICY, url=url, reason=reason)

        return GuardedClient(self.egress, on_blocked=on_blocked, timeout=timeout)

    def close(self) -> None:
        self.conn.close()
