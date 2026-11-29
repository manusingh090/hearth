"""Hearth, end to end: one document in, one finished (or cleanly stopped) run out.

  intake -> extract (quarantined model, or code for bank CSVs) -> validate (code)
  -> plan and act (planner model + executor) -> verify (code) -> report

Every stage is checkpointed in the run row and written to the audit trail. A kill,
a model failure or a crash ends the run with a clear status, never half-silently.
"""

from __future__ import annotations

import asyncio
import logging
import time
import traceback
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from hearth.agent.alerts import on_kill, raise_alert, send_alerts
from hearth.agent.model_calls import ModelCalls
from hearth.agent.paused import PausedDocuments
from hearth.agent.pipeline import DocumentPipeline
from hearth.agent.questions import QuestionStore
from hearth.clock import iso, utcnow
from hearth.connectors.mail import Mailer
from hearth.household import Household
from hearth.intake import IntakeError, ingest
from hearth.ledger import Ledger
from hearth.llm import LLMError, LLMUnavailable, Provider
from hearth.policy.limits import LimitExceeded
from hearth.policy.rules import AutoLimits, RuleStore
from hearth.runtime.cost import PriceTable
from hearth.runtime.events import Actor
from hearth.runtime.killswitch import Killed
from hearth.runtime.run import RunContext, RunStatus
from hearth.runtime.services import Services
from hearth.tools.catalog import ToolEnv, build_tools
from hearth.tools.portal import Endpoints
from hearth.validate.common import set_currency

log = logging.getLogger(__name__)

STATUS_WORDS = {
    "done": "done",
    "awaiting_approval": "waiting for approval",
    "awaiting_answer": "waiting for an answer",
    "needs_human": "needs a person",
    "failed": "failed",
    "killed": "stopped",
    "running": "running",
}
UNFINISHED_REASONS = ("internal error", "run limit reached", "model unavailable", "interrupted")


def unfinished_run(status: str, reason: str) -> bool:
    """A run that ended before Hearth finished the job (so its document was not handled)."""
    return status in ("failed", "killed") or reason.startswith(UNFINISHED_REASONS)


@dataclass
class RunSummary:
    run_id: str
    file: str
    doc_type: str
    status: str
    reason: str
    cost_usd: float
    duration_s: float


class Hearth(DocumentPipeline, ModelCalls, PausedDocuments):
    def __init__(self, services: Services, provider: Provider):
        self.services = services
        self.settings = services.settings
        self.provider = provider
        self.real = self.settings.real
        household = Household.load(self.settings.household_path)
        # Real mode has no portal or bank adapter for real suppliers: email and reminders only.
        self.household = household.without_adapters() if self.real else household
        self.questions = QuestionStore(services.conn)
        self.household.aliases = self.questions.aliases()
        set_currency(self.household.currency)
        self.ledger = Ledger(services.conn, self.settings.out_dir)
        self.digest_enabled = self.real  # the Sunday email; the sandbox has `hearth digest`
        self.rules = RuleStore(
            services.conn,
            self.settings.approval_secret,
            services.limits.max_single_payment,
            AutoLimits.from_toml(self.settings.config_dir / "limits.toml"),
            on_change=services.log_rule,
        )
        self.endpoints = (
            Endpoints({}, None, None)
            if self.real
            else Endpoints.load(
                self.settings.config_dir / "portals.toml", self.settings.sandbox_port
            )
        )
        self.mailer = (
            Mailer(
                self.settings,
                self.household,
                services.conn,
                max_per_day=services.limits.max_emails_per_day,
                last_check=services.kill.check,
            )
            if self.real and self.settings.smtp_ready
            else None
        )
        self.alert_mailer = self._alert_mailer()
        services.kill.on_trip(lambda info: on_kill(self, info))
        self.prices = PriceTable.load(self.settings.config_dir / "prices.toml")
        self.tool_env = env = ToolEnv(
            services,
            self.household,
            self.ledger,
            self.endpoints,
            self.today,
            mailer=self.mailer,
            real=self.real,
        )
        env.hearth = self
        services.register_tools(build_tools(env))

    def _alert_mailer(self) -> Mailer | None:
        """Alerts (agent/alerts.py) go to the household even while the kill switch is
        engaged, so this mailer has no last-moment kill check. It only ever writes to the
        household's own address."""
        if not (self.real and self.settings.smtp_ready):
            return None
        return Mailer(
            self.settings,
            self.household,
            self.services.conn,
            max_per_day=self.services.limits.max_emails_per_day,
        )

    def enable_mail(self, settings: Any) -> None:
        """Use mail settings that arrived after start-up (an app password added to .env)."""
        self.settings = settings
        self.services.settings = settings
        self.services.vault.add(settings.imap_password, "mail_password")
        self.services.vault.add(settings.smtp_password, "mail_password")
        if self.real and settings.smtp_ready:
            self.mailer = Mailer(
                settings,
                self.household,
                self.services.conn,
                max_per_day=self.services.limits.max_emails_per_day,
                last_check=self.services.kill.check,
            )
            self.tool_env.mailer = self.mailer
            self.alert_mailer = self._alert_mailer()

    def shown(self, path: Path) -> str:
        """The path as recorded in traces: relative to the Hearth home, so traces never
        carry the user's own folder names."""
        try:
            return Path(path).resolve().relative_to(self.settings.home.resolve()).as_posix()
        except ValueError:
            return Path(path).name

    def today(self) -> date:
        return self.settings.today or utcnow().date()

    # --- one document -------------------------------------------------------------------

    async def process(self, path: Path, resume: dict[str, Any] | None = None) -> RunSummary:
        """Handle one document. `resume` is an answered question: the run picks up the
        facts already read from the document and carries on with the answer."""
        started = time.monotonic()
        path = Path(path)
        try:
            intake = ingest(path)
        except (IntakeError, OSError) as exc:
            ctx = self.services.start_run(scope=[], doc_path=self.shown(path), kind="unreadable")
            ctx.finish(RunStatus.FAILED, f"could not read the file: {exc}")
            return self._summary(ctx, path, "unknown", started)

        conn = self.services.conn
        seen = conn.execute(
            "SELECT first_run_id FROM documents WHERE sha256 = ?", (intake.sha256,)
        ).fetchone()
        ctx = self.services.start_run(
            scope=[], doc_path=self.shown(path), doc_sha256=intake.sha256, kind=str(intake.kind)
        )
        if seen:
            first = conn.execute(
                "SELECT status, reason FROM runs WHERE id = ?", (seen[0],)
            ).fetchone()
            status, reason = (first[0], first[1] or "") if first else ("unknown", "")
            if unfinished_run(status, reason):
                # Recorded by a version of Hearth that counted a crash as handled: the job
                # was never done, so do it now.
                conn.execute("DELETE FROM documents WHERE sha256 = ?", (intake.sha256,))
                ctx.emit("retrying_unfinished_document", previous_run=seen[0], status=status)
            else:
                ctx.emit("duplicate_document", first_run_id=seen[0], first_status=status)
                ctx.finish(
                    RunStatus.DONE,
                    f"already handled in {seen[0]} ({STATUS_WORDS.get(status, status)}"
                    + (f": {reason}" if reason else "")
                    + "); skipped",
                )
                return self._summary(ctx, path, "duplicate", started)
        earlier = self.services.conn.execute(
            "SELECT run_id, attempts FROM paused WHERE sha256 = ?", (intake.sha256,)
        ).fetchone()
        if earlier:
            ctx.emit("retrying_paused_document", previous_run=earlier[0], attempt=earlier[1] + 1)

        watcher = asyncio.create_task(self.services.kill.watch())
        doc_type = "unknown"
        paused = False
        unfinished = False  # Hearth did not get to the end of its job (crash, limit, model)
        try:
            doc_type = await self._run(ctx, intake, resume)
        except Killed as exc:
            ctx.emit("run_killed", reason=str(exc))
            ctx.finish(RunStatus.KILLED, f"stopped by the kill switch: {exc}")
        except LLMError as exc:
            ctx.emit("llm_unavailable", error=str(exc))
            when = (
                self._pause(intake.sha256, path, ctx.run_id, exc)
                if isinstance(exc, LLMUnavailable)
                else None
            )
            paused = isinstance(exc, LLMUnavailable)
            later = (
                f" It will try again by itself at {when:%H:%M} UTC."
                if when
                else (
                    " It tried several times; run it again with `hearth run` when the model"
                    " is back."
                    if paused
                    else ""
                )
            )
            self.ledger.add_brief_item(
                ctx.run_id,
                "action_needed",
                "warn",
                f"Could not finish {path.name}",
                f"Hearth stopped safely: {exc}.{later}",
            )
            if paused:
                raise_alert(
                    self,
                    f"outage:{utcnow():%Y-%m-%dT%H}",
                    "Hearth could not reach its model",
                    f"{exc}. Hearth paused {path.name} safely and will try again by itself"
                    + (f" at {when:%H:%M} UTC." if when else "; it has stopped retrying.")
                    + " Nothing was paid or sent for it. If this keeps happening, check the"
                    " model provider's status or your key, or set HEARTH_MODEL_FALLBACK.",
                )
            unfinished = True
            ctx.finish(RunStatus.NEEDS_HUMAN, f"model unavailable: {exc}")
        except LimitExceeded as exc:
            unfinished = True
            ctx.emit("limit_exceeded", kind=exc.kind, error=str(exc))
            ctx.finish(RunStatus.NEEDS_HUMAN, f"run limit reached: {exc}")
        except Exception as exc:  # a bug: record it fully and stop cleanly
            unfinished = True
            ctx.emit(
                "run_crashed",
                error=f"{type(exc).__name__}: {exc}",
                traceback=traceback.format_exc()[-4000:],
            )
            ctx.finish(RunStatus.FAILED, f"internal error: {type(exc).__name__}: {exc}")
        finally:
            watcher.cancel()
            if earlier and not paused and ctx.status is not RunStatus.KILLED:
                self._unpause(intake.sha256, ctx.run_id)
            asked = ctx.status is RunStatus.AWAITING_ANSWER
            # Only a document Hearth finished (whatever the verdict, including "a person
            # must look at this") counts as handled. A crash, a run limit or a model error
            # means dropping it again runs it again.
            finished = ctx.status is not RunStatus.KILLED and not paused and not asked
            if finished and not unfinished:
                self.services.conn.execute(
                    "INSERT OR IGNORE INTO documents (sha256, path, first_run_id, seen_at)"
                    " VALUES (?, ?, ?, ?)",
                    (intake.sha256, path.as_posix(), ctx.run_id, iso(utcnow())),
                )
            self.ledger.write_brief_markdown(self.household.name)
            try:
                await send_alerts(self)
            except Exception as exc:  # an alert that can't go out stays on the dashboard
                log.warning("could not send alerts: %s", exc)
        return self._summary(ctx, path, doc_type, started)

    async def notify(self, ctx: RunContext) -> None:
        """Real mode: email the household what this run needs from them. Code decides and
        writes it; the policy engine still checks it (scope, kill switch, DLP)."""
        if not (self.real and self.mailer is not None):
            return
        ctx.scope = ctx.scope | {"notify_household"}
        result = await self.services.executor.call(ctx, "notify_household", {})
        if not result.ok:
            ctx.emit("household_notify_failed", Actor.CODE, error=result.error)

    async def follow_up(self, today: date | None = None) -> list[RunSummary]:
        """Act on what is due in the ledger (see agent/followup.py)."""
        from hearth.agent.followup import run_follow_ups

        return await run_follow_ups(self, today)

    def _summary(self, ctx: RunContext, path: Path, doc_type: str, started: float) -> RunSummary:
        row = self.services.runs.get(ctx.run_id) or {}
        return RunSummary(
            ctx.run_id,
            path.name,
            ctx.artifacts.get("doc_type") or doc_type,
            row.get("status", ctx.status),
            row.get("reason") or "",
            round(ctx.artifacts.get("cost_usd", 0.0), 6),
            round(time.monotonic() - started, 2),
        )

    def record_answer(self, question_id: str, answer: str, by: str) -> dict[str, Any]:
        """Check and store the household's answer (one of the choices, or refused)."""
        q = self.questions.answer(question_id, answer, by)
        self.household.aliases = self.questions.aliases()
        return q

    async def resume(self, q: dict[str, Any]) -> RunSummary:
        """Finish the document a question paused, using the answer."""
        return await self.process(Path(q["path"]), resume=q)

    async def answer(self, question_id: str, answer: str, by: str) -> RunSummary:
        return await self.resume(self.record_answer(question_id, answer, by))

    async def _pay_under_rules(
        self, ctx: RunContext, approvals: list[Any] | None = None
    ) -> list[str]:
        """Approve by standing rule what a rule covers (agent/autopilot.py), then run it
        through the same path as a person's approval. Returns the rule ids used."""
        from hearth.agent.actions import execute_approval
        from hearth.agent.autopilot import apply_rules

        if approvals is None:
            approvals = [
                a for a in self.services.approvals.list("pending") if a.run_id == ctx.run_id
            ]
        used = []
        for aid in await apply_rules(self, ctx, approvals):
            approval = self.services.approvals.get(aid)
            result = await execute_approval(self, aid)
            ctx.emit(
                "rule_action_finished",
                Actor.CODE,
                approval_id=aid,
                ok=result["ok"],
                action_run=result.get("run_id"),
                error=result.get("error"),
            )
            if result["ok"]:
                rule_id = (approval.decided_by or "").removeprefix("rule:")
                used.append(rule_id)
                self.ledger.resolve_brief([approval.run_id], "Paid under your standing rule.")
                self.ledger.add_brief_item(
                    ctx.run_id,
                    "done",
                    "info",
                    f"Paid under your standing rule: {approval.display}"[:120],
                    f"Rule {rule_id} covered it, and every check passed (see the run's"
                    " trace). Revoke the rule on the dashboard at any time.",
                )
        return used
