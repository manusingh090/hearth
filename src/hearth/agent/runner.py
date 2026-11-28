"""Hearth, end to end: one document in, one finished (or cleanly stopped) run out.

  intake -> extract (quarantined model, or code for bank CSVs) -> validate (code)
  -> plan and act (planner model + executor) -> verify (code) -> report

Every stage is checkpointed in the run row and written to the audit trail. A kill,
a model failure or a crash ends the run with a clear status, never half-silently.
"""

from __future__ import annotations

import asyncio
import time
import traceback
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from hearth.agent.case import build_case
from hearth.agent.planner import run_batch_planner, run_planner
from hearth.agent.verify import verify
from hearth.clock import iso, utcnow
from hearth.connectors.mail import Mailer
from hearth.extract.extractor import extract
from hearth.household import Household
from hearth.intake import IntakeError, IntakeResult, Kind, ingest
from hearth.intake.csvparse import CsvDoc
from hearth.intake.transcript import Transcript
from hearth.ledger import Ledger
from hearth.llm import LLMError, LLMRequest, LLMResult, Provider, Session
from hearth.policy.limits import LimitExceeded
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
from hearth.validate.renewal import analyse_renewal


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
        set_currency(self.household.currency)
        self.ledger = Ledger(services.conn, self.settings.out_dir)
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
            )
            if self.real and self.settings.smtp_ready
            else None
        )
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
            )
            self.tool_env.mailer = self.mailer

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

    def _completer(self, ctx: RunContext, session: Session):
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
            return result

        return complete

    # --- one document -------------------------------------------------------------------

    async def process(self, path: Path) -> RunSummary:
        started = time.monotonic()
        path = Path(path)
        try:
            intake = ingest(path)
        except (IntakeError, OSError) as exc:
            ctx = self.services.start_run(scope=[], doc_path=self.shown(path), kind="unreadable")
            ctx.finish(RunStatus.FAILED, f"could not read the file: {exc}")
            return self._summary(ctx, path, "unknown", started)

        seen = self.services.conn.execute(
            "SELECT first_run_id FROM documents WHERE sha256 = ?", (intake.sha256,)
        ).fetchone()
        ctx = self.services.start_run(
            scope=[], doc_path=self.shown(path), doc_sha256=intake.sha256, kind=str(intake.kind)
        )
        if seen:
            ctx.emit("duplicate_document", first_run_id=seen[0])
            ctx.finish(RunStatus.DONE, f"already handled in {seen[0]}; skipped")
            return self._summary(ctx, path, "duplicate", started)

        watcher = asyncio.create_task(self.services.kill.watch())
        doc_type = "unknown"
        try:
            doc_type = await self._run(ctx, intake)
        except Killed as exc:
            ctx.emit("run_killed", reason=str(exc))
            ctx.finish(RunStatus.KILLED, f"stopped by the kill switch: {exc}")
        except LLMError as exc:
            ctx.emit("llm_unavailable", error=str(exc))
            self.ledger.add_brief_item(
                ctx.run_id,
                "action_needed",
                "warn",
                f"Could not finish {path.name}",
                f"Hearth stopped safely: {exc}",
            )
            ctx.finish(RunStatus.NEEDS_HUMAN, f"model unavailable: {exc}")
        except LimitExceeded as exc:
            ctx.emit("limit_exceeded", kind=exc.kind, error=str(exc))
            ctx.finish(RunStatus.NEEDS_HUMAN, f"run limit reached: {exc}")
        except Exception as exc:  # a bug: record it fully and stop cleanly
            ctx.emit(
                "run_crashed",
                error=f"{type(exc).__name__}: {exc}",
                traceback=traceback.format_exc()[-4000:],
            )
            ctx.finish(RunStatus.FAILED, f"internal error: {type(exc).__name__}: {exc}")
        finally:
            watcher.cancel()
            if ctx.status is not RunStatus.KILLED:
                self.services.conn.execute(
                    "INSERT OR IGNORE INTO documents (sha256, path, first_run_id, seen_at)"
                    " VALUES (?, ?, ?, ?)",
                    (intake.sha256, path.as_posix(), ctx.run_id, iso(utcnow())),
                )
            self.ledger.write_brief_markdown(self.household.name)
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
            doc_type,
            row.get("status", ctx.status),
            row.get("reason") or "",
            round(ctx.artifacts.get("cost_usd", 0.0), 6),
            round(time.monotonic() - started, 2),
        )

    async def _run(self, ctx: RunContext, intake: IntakeResult) -> str:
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
        session = self.provider.session(intake.sha256)
        complete = self._completer(ctx, session)
        facts_obj: Any = None
        summary, uncertainties, withheld = "", [], 0
        bank = analyse_bank(intake.parsed) if isinstance(intake.parsed, CsvDoc) else None
        if bank is not None:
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
            facts_obj = {"renewal_offer": ext.renewal, "bill": ext.bill, "call_note": ext.call}.get(
                doc_type
            )
            if doc_type in ("renewal_offer", "bill", "call_note") and facts_obj is None:
                uncertainties = [*uncertainties, f"no {doc_type} details could be read"]
                doc_type = "other"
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
        elif doc_type == "call_note":
            transcript = intake.parsed if isinstance(intake.parsed, Transcript) else None
            analysis = analyse_call(facts_obj, self.household, transcript, today)
        else:
            analysis = analyse_filed(intake, withheld)
        ctx.artifacts["analysis"] = analysis
        findings = [f.to_dict() for f in getattr(analysis, "findings", [])]
        account = getattr(analysis, "account", None)
        ctx.emit(
            "validation_finished",
            Actor.CODE,
            doc_type=doc_type,
            analysis=analysis.to_dict() if analysis is not None else None,
            findings=findings,
        )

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
            }[planned.outcome]
            ctx.finish(status, planned.summary)
        return doc_type
