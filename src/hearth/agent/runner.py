"""Hearth, end to end: one document in, one finished (or cleanly stopped) run out.

  intake -> extract (quarantined model, or code for bank CSVs) -> validate (code)
  -> plan and act (planner model + executor) -> verify (code) -> report

Every stage is checkpointed in the run row and written to the audit trail. A kill,
a model failure or a crash ends the run with a clear status, never half-silently.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from hearth.agent.alerts import on_kill, raise_alert, send_alerts
from hearth.agent.case import build_case
from hearth.agent.planner import run_batch_planner, run_planner
from hearth.agent.questions import QuestionStore, apply_answers, question_for
from hearth.agent.verify import verify
from hearth.clock import iso, utcnow
from hearth.config import fallback_models
from hearth.connectors.mail import Mailer
from hearth.extract.extractor import extract
from hearth.extract.schemas import (
    BillFacts,
    CallFacts,
    ReceiptFacts,
    RenewalFacts,
    ReplyFacts,
    TravelFacts,
)
from hearth.household import Account, Household
from hearth.intake import IntakeError, IntakeResult, Kind, ingest
from hearth.intake.csvparse import CsvDoc
from hearth.intake.eml import EmailDoc
from hearth.intake.transcript import Transcript
from hearth.ledger import Ledger
from hearth.llm import LLMError, LLMRequest, LLMResult, LLMUnavailable, Provider, Session
from hearth.policy.limits import LimitExceeded
from hearth.policy.provenance import check_provenance
from hearth.policy.rules import AutoLimits, RuleStore
from hearth.runtime.cost import PriceTable
from hearth.runtime.events import Actor
from hearth.runtime.killswitch import Killed
from hearth.runtime.run import RunContext, RunStatus, Stage
from hearth.runtime.services import Services
from hearth.tools.catalog import ToolEnv, build_tools, scope_for
from hearth.tools.portal import Endpoints
from hearth.validate.bank import analyse_bank
from hearth.validate.bill import analyse_bill
from hearth.validate.call import analyse_call
from hearth.validate.common import Finding, set_currency
from hearth.validate.filed import analyse_filed
from hearth.validate.receipt import analyse_receipt
from hearth.validate.renewal import analyse_renewal
from hearth.validate.reply import analyse_reply
from hearth.validate.travel import analyse_travel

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


def not_really_a(doc_type: str, facts: Any) -> str | None:
    """Code's check on the extractor's label, for labels that would create records."""
    if doc_type == "receipt" and facts is not None:
        if facts.total is None or not facts.purchase_date or not facts.items:
            return "not a receipt: no purchase date, items and total (a shop page or price list?)"
    if doc_type == "travel_booking" and facts is not None:
        if not facts.booking_reference and not facts.segments:
            return "not a booking: no booking reference or journey"
    return None


# When the model is down, a document is tried again after these many minutes, then left
# for a person (`hearth run <file>`, or a dashboard restart, tries again).
RETRY_AFTER_MIN = (5, 15, 60, 240)


@dataclass
class RunSummary:
    run_id: str
    file: str
    doc_type: str
    status: str
    reason: str
    cost_usd: float
    duration_s: float


class Hearth:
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

    # --- model calls, guarded and metered -----------------------------------------------

    def _completer(
        self, ctx: RunContext, session: Session
    ) -> Callable[[str, LLMRequest], Awaitable[LLMResult]]:
        async def complete(purpose: str, req: LLMRequest) -> LLMResult:
            ctx.kill.check()
            ctx.budget.check_time()
            started = time.monotonic()
            ctx.emit(
                "llm_call_started",
                Actor.CODE,
                purpose=purpose,
                model=req.model,
                mode=session.mode,
                messages=len(req.messages),
                tools=len(req.tools),
            )
            try:
                result = await ctx.kill.run_guarded(session.complete(purpose, req))
            except LLMUnavailable as exc:
                # The model is down (rate limit, quota, outage): try the backup model once,
                # and say so in the trace. Replays have no backup recordings. A kill
                # pulled meanwhile wins: no backup model, no retry.
                ctx.kill.check()
                backups = (
                    [] if session.mode == "replay" else fallback_models(self.settings, req.model)
                )
                if not backups:
                    raise
                ctx.emit(
                    "llm_fallback",
                    Actor.CODE,
                    purpose=purpose,
                    model=req.model,
                    fallback=backups[0],
                    error=str(exc)[:300],
                )
                req = replace(req, model=backups[0])
                result = await ctx.kill.run_guarded(session.complete(purpose, req))
            tokens = result.usage.get("input_tokens", 0) + result.usage.get("output_tokens", 0)
            cost = self.prices.cost_usd(result.model or req.model, result.usage)
            ctx.artifacts["cost_usd"] = ctx.artifacts.get("cost_usd", 0.0) + cost
            ctx.emit(
                "llm_call_finished",
                Actor.CODE,
                purpose=purpose,
                model=result.model,
                mode=session.mode,
                stop=result.stop,
                usage=result.usage,
                cost_usd=cost,
                cost_total_usd=round(ctx.artifacts["cost_usd"], 6),
                tool_calls=[c.name for c in result.tool_calls],
                seconds=round(time.monotonic() - started, 2),
            )
            ctx.budget.charge_llm(tokens)
            if self.services.tripwires is not None:
                self.services.tripwires.add_tokens(ctx, tokens)
            return result

        return complete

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

    async def _run(
        self, ctx: RunContext, intake: IntakeResult, resume: dict[str, Any] | None = None
    ) -> str:
        today = self.today()
        ctx.artifacts["doc"] = {"sha256": intake.sha256, "path": intake.path}

        # 1. intake ------------------------------------------------------------------------
        ctx.set_stage(Stage.INTAKE)
        for secret in intake.secrets:
            ctx.add_secret(secret.value, secret.label)
        for span in intake.untrusted_spans():
            ctx.add_untrusted(span)
        ctx.emit(
            "intake_finished",
            Actor.INTAKE,
            **(intake.summary() | {"path": self.shown(Path(intake.path))}),
        )

        # 2. extract -----------------------------------------------------------------------
        ctx.set_stage(Stage.EXTRACT)
        # A resumed run records and replays its own model calls, keyed by the answer, so
        # the first run's recording is kept and both can be replayed without a key.
        key = (
            intake.sha256
            if resume is None
            else hashlib.sha256(
                f"{intake.sha256}:{resume['kind']}:{resume['answer']}".encode()
            ).hexdigest()
        )
        if self.real:
            # Real and trial mode plan differently (switch by email, no portal), so they
            # record and replay their own responses, apart from the sandbox's.
            key = hashlib.sha256(f"{key}:real-mode".encode()).hexdigest()
        session = self.provider.session(key)
        complete = self._completer(ctx, session)
        facts_obj: Any = None
        summary, uncertainties, withheld = "", [], 0
        bank = analyse_bank(intake.parsed) if isinstance(intake.parsed, CsvDoc) else None
        if resume is not None:
            # Carry on from the facts read last time; the model does not read it again.
            ext = resume["extraction"]
            doc_type, summary = ext["doc_type"], ext["summary"]
            withheld, uncertainties = ext["withheld"], ext["uncertainties"]
            schema: dict[str, type[BaseModel]] = {
                "renewal_offer": RenewalFacts,
                "bill": BillFacts,
                "call_note": CallFacts,
                "supplier_reply": ReplyFacts,
                "travel_booking": TravelFacts,
                "receipt": ReceiptFacts,
            }
            facts_obj = schema[doc_type].model_validate(ext["facts"]) if ext["facts"] else None
            self.ledger.resolve_brief([resume["run_id"]], f"You answered: {resume['answer']}.")
            ctx.emit(
                "resumed_with_answer",
                Actor.HUMAN,
                question_id=resume["id"],
                question=resume["prompt"],
                answer=resume["answer"],
                answered_by=resume["answered_by"],
                previous_run=resume["run_id"],
            )
        elif bank is not None:
            doc_type = "bank_statement"
            summary = f"bank export with {len(intake.parsed.rows)} rows"
        elif intake.kind in (Kind.UNKNOWN, Kind.CSV) or not intake.visible_text.strip():
            doc_type, summary = "other", f"{intake.kind} file Hearth does not handle"
        else:
            outcome = await extract(
                complete,
                self.settings.model_extractor,
                self.settings.extractor_effort,
                intake,
                today,
            )
            ext = outcome.extraction
            withheld, summary, uncertainties = outcome.withheld, ext.summary, ext.uncertainties
            doc_type = ext.doc_type
            facts_obj = {
                "renewal_offer": ext.renewal,
                "bill": ext.bill,
                "call_note": ext.call,
                "supplier_reply": ext.reply,
                "travel_booking": ext.travel,
                "receipt": ext.receipt,
            }.get(doc_type)
            if (
                doc_type
                in (
                    "renewal_offer",
                    "bill",
                    "call_note",
                    "supplier_reply",
                    "travel_booking",
                    "receipt",
                )
                and facts_obj is None
            ):
                uncertainties = [*uncertainties, f"no {doc_type} details could be read"]
                doc_type = "other"
            not_really = not_really_a(doc_type, facts_obj)
            if not_really:
                # A product page is not a receipt, a timetable is not a booking: file it.
                uncertainties = [*uncertainties, not_really]
                doc_type, facts_obj = "other", None
            ctx.emit(
                "extraction_finished",
                Actor.EXTRACTOR,
                doc_type=doc_type,
                summary=summary,
                withheld=withheld,
                attempts=outcome.attempts,
                facts=facts_obj.model_dump(mode="json") if facts_obj else None,
                uncertainties=uncertainties,
            )
        extraction = {
            "doc_type": doc_type,
            "summary": summary,
            "withheld": withheld,
            "uncertainties": uncertainties,
            "facts": facts_obj.model_dump(mode="json") if facts_obj is not None else None,
        }
        answers = self.questions.answers_for(intake.sha256)
        facts_obj = apply_answers(doc_type, facts_obj, answers)
        ctx.artifacts["doc_type"] = doc_type
        ctx.artifacts["facts"] = facts_obj

        # 3. validate ----------------------------------------------------------------------
        ctx.set_stage(Stage.VALIDATE)
        analysis: Any = None
        if doc_type == "renewal_offer":
            analysis = analyse_renewal(facts_obj, self.household, today)
        elif doc_type == "bill":
            analysis = analyse_bill(facts_obj, self.household, self.ledger, today)
            if any(f.code == "encoding_suspect" for f in intake.flags):
                analysis.findings.append(
                    Finding(
                        "encoding_repaired",
                        "info",
                        "the file's declared encoding was wrong; text was decoded as "
                        f"{intake.encoding}",
                    )
                )
        elif doc_type == "bank_statement":
            analysis = bank
        elif doc_type == "travel_booking":
            analysis = analyse_travel(facts_obj, self.household, today)
        elif doc_type == "receipt":
            analysis = analyse_receipt(facts_obj, self.ledger)
        elif doc_type == "supplier_reply":
            email = intake.parsed if isinstance(intake.parsed, EmailDoc) else None
            analysis = analyse_reply(
                facts_obj, self.household, self.ledger, email.from_domain if email else None
            )
        elif doc_type == "call_note":
            transcript = intake.parsed if isinstance(intake.parsed, Transcript) else None
            analysis = analyse_call(facts_obj, self.household, transcript, today)
        else:
            analysis = analyse_filed(intake, withheld)
        ctx.artifacts["analysis"] = analysis
        if isinstance(getattr(analysis, "account", None), Account):
            from hearth.agent.autopilot import save_provenance

            origin = check_provenance(intake, analysis.account)
            save_provenance(self, ctx.run_id, origin)
            ctx.emit("provenance_checked", Actor.CODE, **origin.to_dict())
        if hasattr(analysis, "findings"):
            for kind, given in answers.items():
                analysis.findings.append(
                    Finding("household_answered", "info", f"{kind.replace('_', ' ')}: {given}")
                )
        findings = [f.to_dict() for f in getattr(analysis, "findings", [])]
        account = getattr(analysis, "account", None)
        ctx.emit(
            "validation_finished",
            Actor.CODE,
            doc_type=doc_type,
            analysis=analysis.to_dict() if analysis is not None else None,
            findings=findings,
        )

        # 3b. not ours, or unclear: file it, or ask one question and stop here -----------------
        name = Path(intake.path).name
        match = getattr(analysis, "match", None)
        if match is not None and match.by == "household_said_no":
            self.ledger.add_brief_item(
                ctx.run_id, "done", "info", f"Filed {name}", f"{match.problem}; no action taken."
            )
            ctx.finish(RunStatus.DONE, "filed: the household said this is not their account")
            return doc_type
        question = question_for(doc_type, analysis, facts_obj, answers)
        if question is not None:
            qid = self.questions.ask(
                ctx.run_id,
                intake.sha256,
                Path(intake.path).resolve().as_posix(),
                question,
                extraction,
            )
            ctx.emit(
                "question_asked",
                Actor.CODE,
                question_id=qid,
                kind=question.kind,
                question=question.prompt,
                options=question.options,
            )
            self.ledger.add_brief_item(
                ctx.run_id,
                "action_needed",
                "info",
                f"Question: {question.prompt}"[:90],
                f"About {name}. Choose {' / '.join(question.options)} on the dashboard"
                f' (Approvals), or run: hearth answer {qid} "<choice>". Hearth finishes'
                " the job by itself once you answer.",
            )
            await self.notify(ctx)
            ctx.finish(RunStatus.AWAITING_ANSWER, f"asked: {question.prompt}")
            return doc_type

        # 4. plan and act ------------------------------------------------------------------
        ctx.set_stage(Stage.PLAN)
        scope = scope_for(doc_type, account is not None, real=self.real)
        ctx.scope = frozenset(scope)
        case = build_case(
            today=today,
            intake=intake,
            doc_type=doc_type,
            summary=summary,
            facts=facts_obj.model_dump(mode="json") if facts_obj else None,
            analysis=analysis.to_dict() if analysis is not None else None,
            findings=findings,
            account=account.to_dict() if account else None,
            household=self.household,
            withheld=withheld,
            uncertainties=uncertainties,
        )
        case = ctx.vault.redact(case)
        ctx.emit("plan_started", Actor.CODE, scope=scope, case=case)
        planner = run_batch_planner if self.settings.planner_mode == "batch" else run_planner
        planned = await planner(
            ctx,
            self.services.executor,
            complete,
            self.settings.model_planner,
            self.settings.planner_effort,
            case,
            scope,
            doc_type,
        )
        ctx.emit(
            "plan_finished",
            Actor.PLANNER,
            outcome=planned.outcome,
            summary=planned.summary,
            turns=planned.turns,
            tool_calls=planned.tool_calls,
        )

        # 5. verify ------------------------------------------------------------------------
        ctx.set_stage(Stage.VERIFY)
        secrets = [s.value for s in intake.secrets]
        report = verify(
            ctx.run_id,
            ctx.artifacts,
            planned.outcome,
            self.ledger,
            self.services.approvals,
            secrets,
        )
        ctx.emit("verify_finished", Actor.CODE, ok=report.ok, checks=report.checks)

        # 5b. standing rules: a routine bill a rule covers is paid with nobody involved ------
        plan_outcome, summary_line = planned.outcome, planned.summary
        if report.ok and plan_outcome == "awaiting_approval":
            paid = await self._pay_under_rules(ctx)
            left = [a for a in self.services.approvals.list("pending") if a.run_id == ctx.run_id]
            if paid and not left:
                plan_outcome = "done"
                summary_line = f"paid under your standing rule ({', '.join(paid)})"

        # 6. report ------------------------------------------------------------------------
        ctx.set_stage(Stage.REPORT)
        if not report.ok:
            self.ledger.add_brief_item(
                ctx.run_id,
                "action_needed",
                "warn",
                f"Check {Path(intake.path).name}",
                "Hearth's own checks failed: " + "; ".join(report.problems),
            )
        await self.notify(ctx)
        if not report.ok:
            ctx.finish(RunStatus.NEEDS_HUMAN, "verification failed: " + "; ".join(report.problems))
        else:
            status = {
                "done": RunStatus.DONE,
                "awaiting_approval": RunStatus.AWAITING_APPROVAL,
                "needs_human": RunStatus.NEEDS_HUMAN,
            }[plan_outcome]
            ctx.finish(status, summary_line)
        return doc_type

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
