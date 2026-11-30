"""Composition root: builds every long-lived service from Settings, in one place."""

from __future__ import annotations

import logging
import sqlite3
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from hearth.audit.chain import VerifyReport, audit_key, verify_file
from hearth.audit.manifest import (
    MANIFEST_FILE,
    PUBLIC_KEY_FILE,
    Manifest,
    ManifestError,
    signed_name,
)
from hearth.audit.manifest import load as load_manifest
from hearth.audit.manifest import present as manifest_present
from hearth.clock import Clock, iso, new_id, utcnow
from hearth.config import Settings
from hearth.policy.approvals import ApprovalStore
from hearth.policy.autonomy import Autonomy
from hearth.policy.egress import EgressPolicy, GuardedClient
from hearth.policy.engine import PolicyEngine
from hearth.policy.limits import Limits, PaymentGuard, RunBudget
from hearth.runtime import db, liveness
from hearth.runtime.control import (
    CONTROL_FILE,
    MISSING,
    ControlLog,
    control_path,
    kill_info,
    last_actions,
)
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


log = logging.getLogger(__name__)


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
    kill_effects: dict[str, Any] = field(default_factory=dict)  # of this process's kill
    manifest_cache: tuple[tuple[int, ...], Manifest | ManifestError] | None = None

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
        tripped: dict[str, Any] = {}  # what this process's kill listeners did, for the log

        def on_kill(info: dict[str, Any]) -> None:
            tripped["voided"] = approvals.void_open(f"kill switch: {info.get('reason', '')}")
            tripped["paused"] = suspend_rules(conn, f"kill:{info.get('by', 'unknown')}", now())

        kill.on_trip(on_kill)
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
            control_path(settings),
            settings.traces_dir,
            key=key,
            anchor=svc.anchor,
            recorded=lambda: svc.expected_head(CONTROL_FILE),
            on_missing=lambda record: kill.hold(kill_info(record)),
        )
        svc.kill_effects = tripped
        approvals.on_decision = svc.log_approval
        kill.resume_logged = svc._resume_logged
        kill.on_notice(svc._log_file_kill)
        kill.on_removed(svc._log_file_removed)
        svc.tripwires = Tripwires(wires, conn, svc.stop)
        svc.autonomy = Autonomy.load(settings.config_dir / "autonomy.toml")
        svc.executor.tripwires = svc.tripwires
        svc._reconcile_kill()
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
                last_actions=last_actions(
                    self.settings.traces_dir,
                    run_ids={r[0] for r in self.conn.execute("SELECT id FROM runs")},
                ),
            )
        return info

    # Decisions a person (or a rule, or the undo window) makes, in the control log too:
    # a denial or a rule change otherwise leaves no hash-chained record.

    def log_approval(self, approval: Any, decision: str, by: str) -> None:
        if self.control is None:
            return
        self.control.append(
            "approval_decided",
            by,
            self.vault.redact(f"{decision}: {approval.display}")[:300],
            decision=decision,
            approval_id=approval.id,
            run_id=approval.run_id,
            tool=approval.tool,
            digest=approval.digest,
        )

    def log_rule(self, rule: Any, change: str, by: str) -> None:
        if self.control is None:
            return
        self.control.append(
            "rule_changed",
            by,
            f"rule {change}: {rule.action} for {rule.payee}, up to {rule.max_pence / 100:.2f}",
            change=change,
            rule_id=rule.id,
            action=rule.action,
            payee=rule.payee,
            max_pence=rule.max_pence,
            expires_at=rule.expires_at,
        )

    # A KILL file made or deleted by hand: the control log still says what happened.

    def _resume_logged(self) -> bool:
        return self.control is not None and self.control.open_kill() is None

    def _log_file_kill(self, info: dict[str, Any]) -> None:
        """A KILL file this process did not write, and no kill in the log: log it."""
        if self.control is None or self.control.open_kill() is not None:
            return
        self.control.append(
            "kill_engaged",
            "file",
            info.get("reason") or "KILL file created",
            kill_ts=info.get("ts"),
            made_by="a KILL file created outside Hearth",
            runs_in_progress=[
                r[0] for r in self.conn.execute("SELECT id FROM runs WHERE status = 'running'")
            ],
            approvals_voided_count=self.kill_effects.get("voided", 0),
            rules_paused=self.kill_effects.get("paused", []),
            last_actions=last_actions(
                self.settings.traces_dir,
                run_ids={r[0] for r in self.conn.execute("SELECT id FROM runs")},
            ),
        )

    def _log_file_removed(self, info: dict[str, Any]) -> None:
        if self.control is None:
            return
        last = self.control.records()[-1:] if self.control.path.exists() else []
        if last and last[0].get("type") in ("kill_file_removed", MISSING):
            return  # another process already logged it, or the log itself was deleted
        self.control.append(
            "kill_file_removed",
            "file",
            "KILL file removed without a resume; still stopped",
            kill_ts=info.get("ts"),
            kill_reason=info.get("reason"),
            kill_by=info.get("by"),
        )

    def _reconcile_kill(self) -> None:
        """At start, the KILL file and the control log agree: a KILL file made by hand is
        logged (engaged() notices it), and a kill whose file was deleted while no Hearth was
        running is put back."""
        if self.kill.engaged() or self.control is None:
            return
        try:
            open_kill = self.control.open_kill()
        except (OSError, ValueError):
            log.exception("could not read the control log")
            return
        if open_kill is not None:
            self.kill.hold(kill_info(open_kill))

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
        another Hearth, such as a committed log from another clone: chain and ending, since
        its seal was made with that Hearth's secret; the report says so. Either way, a trail
        in the repository's signed folders is also checked against the signed manifest
        (audit/manifest.py), so one rewritten with fresh hashes is caught."""
        path = Path(path)
        report = self._verify_trace(path)
        return self._against_manifest(path, report)

    def _manifest(self) -> Manifest | ManifestError | None:
        root = self.settings.home
        if not manifest_present(root):
            return None
        stamp = tuple(
            (root / f).stat().st_mtime_ns if (root / f).exists() else 0
            for f in (MANIFEST_FILE, PUBLIC_KEY_FILE)
        )
        if self.manifest_cache is None or self.manifest_cache[0] != stamp:
            try:
                found: Manifest | ManifestError = load_manifest(root)
            except ManifestError as exc:
                found = exc
            self.manifest_cache = (stamp, found)
        return self.manifest_cache[1]

    def _listed(self, path: Path) -> bool:
        """In the repository's signed manifest (a committed trail)."""
        manifest = self._manifest()
        if not isinstance(manifest, Manifest):
            return False
        name = manifest.covers(path)
        return name is not None and name in manifest.trails

    def _against_manifest(self, path: Path, report: VerifyReport) -> VerifyReport:
        if not report.ok:
            return report
        manifest = self._manifest()
        if manifest is None or signed_name(self.settings.home, path) is None:
            return report
        if isinstance(manifest, ManifestError):
            return replace(report, ok=False, error=f"signed manifest: {manifest}")
        name = manifest.covers(path)  # None: not in a signed folder, or not committed
        if name is None or (name not in manifest.trails and report.seal == "verified"):
            return report  # a run of your own, not part of the repository (or signed) yet
        why = manifest.check(path, report.events, report.last_hash)
        if why:
            return replace(report, ok=False, error=why)
        return replace(report, signed=True)

    def _verify_trace(self, path: Path) -> VerifyReport:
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
                if not self._listed(path):
                    # In this Hearth's own folder a trail is its own (its seal checks out with
                    # this Hearth's key) or a committed one the signed manifest vouches for.
                    # Anything else was put there: fresh hashes and junk seals included.
                    why = mine.error if not mine.ok else "no seals"
                    return replace(
                        mine,
                        ok=False,
                        error=f"not written by this Hearth ({why}) and not a committed,"
                        " signed trail",
                    )
            report = verify_file(path, require_end=is_run)
            if report.ok and in_own_dir and report.seal == "unsealed" and not self._listed(path):
                # Hearth seals every line it writes now. An unsealed trail in its own folder
                # that its database never heard of was put there, not written by it (a
                # committed one is fine: the signed manifest vouches for it).
                return replace(
                    report,
                    ok=False,
                    error="not sealed and not in this Hearth's database: not written by it",
                )
            return report
        require_end = is_run and (row is None or row["status"] != "running")
        report = verify_file(path, key=self.audit_key, expected=expected, require_end=require_end)
        if report.ok and report.seal == "verified" and expected is None:
            return replace(
                report, ok=False, error="sealed by this Hearth, but missing from its database"
            )
        return report

    def resume(self, reason: str, by: str) -> bool:
        """Clear the kill switch. Only a person does this, and must say why. The resume is
        logged before the KILL file goes, so another process that sees the file gone finds
        the resume in the log (and without one, puts the file back)."""
        reason = (reason or "").strip()
        if not reason:
            raise ValueError("say why it is safe to resume (--reason)")
        was = self.kill.info()
        if was is None:
            return False
        if self.control is not None:
            self.control.append(
                "kill_cleared",
                by,
                reason[:300],
                kill_ts=was.get("ts"),
                kill_reason=was.get("reason"),
                kill_by=was.get("by"),
                stopped_in_ms=was.get("stopped_in_ms"),
            )
        self.kill.clear()
        return True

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
