"""One document, from intake to report: read, extract, check in code, ask if unclear,
plan and act through the policy engine, verify, report."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from hearth.agent.case import build_case
from hearth.agent.planner import run_batch_planner, run_planner
from hearth.agent.questions import QuestionStore, apply_answers, question_for
from hearth.agent.verify import verify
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
from hearth.intake import IntakeResult, Kind
from hearth.intake.csvparse import CsvDoc
from hearth.intake.eml import EmailDoc
from hearth.intake.transcript import Transcript
from hearth.ledger import Ledger
from hearth.llm import LLMRequest, LLMResult, Provider, Session
from hearth.policy.provenance import check_provenance
from hearth.runtime.events import Actor, actor_for
from hearth.runtime.run import RunContext, RunStatus, Stage
from hearth.runtime.services import Services
from hearth.tools.catalog import scope_for
from hearth.validate.bank import analyse_bank
from hearth.validate.bill import analyse_bill
from hearth.validate.call import analyse_call
from hearth.validate.common import Finding
from hearth.validate.filed import analyse_filed
from hearth.validate.receipt import analyse_receipt
from hearth.validate.renewal import analyse_renewal
from hearth.validate.reply import ReplyAnalysis, analyse_reply
from hearth.validate.travel import analyse_travel

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth

log = logging.getLogger(__name__)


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


class DocumentPipeline:
    """Part of Hearth (agent/runner.py)."""

    if TYPE_CHECKING:
        services: Services
        settings: Any
        provider: Provider
        real: bool
        household: Household
        questions: QuestionStore
        ledger: Ledger

        def today(self) -> date: ...

        def shown(self, path: Path) -> str: ...

        async def notify(self, ctx: RunContext) -> None: ...

        def _completer(
            self, ctx: RunContext, session: Session
        ) -> Callable[[str, LLMRequest], Awaitable[LLMResult]]: ...

        async def _pay_under_rules(
            self, ctx: RunContext, approvals: list[Any] | None = None
        ) -> list[str]: ...

    def _payment_requests(self) -> dict[tuple[str, str], str]:
        """Bill payments already asked for: (payee, reference) -> "paid" (an approval was
        used) or "open" (one is waiting or approved)."""
        out: dict[tuple[str, str], str] = {}
        for a in self.services.approvals.list():
            if a.tool != "bank_pay_bill":
                continue
            k = (str(a.args.get("payee")), str(a.args.get("reference")))
            if a.status == "used":
                out[k] = "paid"
            elif a.status in ("pending", "approved") and out.get(k) != "paid":
                out[k] = "open"
        return out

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
        for token in intake.untrusted_tokens():
            ctx.add_untrusted_token(token)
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
                actor_for(resume["answered_by"]),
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
            doubts = [f.code for f in intake.flags] + (["hidden_content"] if intake.hidden else [])
            analysis = analyse_bill(
                facts_obj,
                self.household,
                self.ledger,
                today,
                visible_text=intake.visible_text,
                doubts=doubts,
                doc_sha=intake.sha256,
                payment_requests=self._payment_requests(),
            )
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

            origin = check_provenance(
                intake,
                analysis.account,
                require_auth=self.real,
                auth_server=self.settings.auth_server,
            )
            save_provenance(cast("Hearth", self), ctx.run_id, origin)
            ctx.emit("provenance_checked", Actor.CODE, **origin.to_dict())
            # A supplier's reply settles a switch (and stops its renewal reminder) only if
            # your own mail server vouched for where it came from (real and trial mode:
            # DKIM signed by the supplier's domain). A From: line is only a claim: in the
            # sandbox, where an email is a file in the inbox, a reply always goes to you.
            # (A household file, a letter you scanned yourself, is yours: it is vouched for.)
            vouched = origin.authenticated or (origin.ok and origin.source == "household file")
            if isinstance(analysis, ReplyAnalysis) and not vouched:
                why = (
                    "; ".join(origin.reasons)
                    if origin.reasons
                    else "no mail server checked it: in the sandbox an email is only a file"
                )
                analysis.action = "review"
                analysis.findings.append(
                    Finding(
                        "origin_not_certain",
                        "error",
                        f"where this reply came from is not certain ({why}): a person checks it",
                    )
                )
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
