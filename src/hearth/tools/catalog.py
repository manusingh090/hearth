"""Every tool Hearth has, its tier, and which document types may use it.

Design rules enforced here, in code:
- Tools take facts from the run's validated artifacts, not from the model. The
  planner names a plan or writes a note; it never supplies an account number,
  an amount, a URL or an email address.
- The planner can only *request* irreversible actions. The three irreversible
  tools (confirm a switch, pay a bill, send an email) are never offered to the
  model; code runs them after a human approves, through the same policy engine.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from hearth.clock import iso
from hearth.connectors.mail import Mailer
from hearth.household import Household
from hearth.ledger import Ledger, pence
from hearth.policy import dlp
from hearth.policy.tiers import Tier
from hearth.runtime.events import Actor
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.portal import Endpoints, call_json
from hearth.validate.bank import BankAnalysis
from hearth.validate.bill import BillAnalysis
from hearth.validate.call import CallAnalysis
from hearth.validate.common import add_working_days, cash, parse_date
from hearth.validate.receipt import ReceiptAnalysis
from hearth.validate.renewal import RenewalAnalysis
from hearth.validate.reply import ReplyAnalysis
from hearth.validate.travel import TravelAnalysis

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext
    from hearth.runtime.services import Services


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_In):
    pass


class BriefIn(_In):
    section: Literal["action_needed", "done", "watch", "security"]
    severity: Literal["info", "warn", "high"]
    title: str
    body: str


class ReminderIn(_In):
    date: str
    title: str
    note: str


class FinishIn(_In):
    outcome: Literal["done", "awaiting_approval", "needs_human"]
    summary: str


class PrepareIn(_In):
    plan_name: str


class QuoteIn(_In):
    quote_id: str


class SwitchApprovalIn(_In):
    quote_id: str
    reason: str


class RenewalRecordIn(_In):
    decision: Literal["switch_requested", "keep_current", "needs_review"]
    chosen_plan: str | None = None
    quote_id: str | None = None
    note: str


class BillRecordIn(_In):
    status: Literal["due", "paid", "disputed", "needs_review"]
    note: str


class DraftIn(_In):
    subject: str
    body: str


class ReasonIn(_In):
    reason: str


class SendApprovalIn(_In):
    draft_id: str
    reason: str


class SettleIn(_In):
    outcome: Literal["switched", "refused"]
    note: str


class ClaimIn(_In):
    subject: str
    note: str


class ConfirmSwitchIn(_In):
    supplier: str
    account: str
    quote_id: str


class PayIn(_In):
    payee: str
    amount: Decimal
    reference: str


class SendIn(_In):
    draft_id: str


class KeyIn(_In):
    key: str


class BillIdIn(_In):
    bill_id: str


class ClaimIdIn(_In):
    claim_id: str


class ApprovalIdIn(_In):
    approval_id: str


class NoteIn(_In):
    note: str


BASE = ["brief_add", "finish_run"]
SCOPES: dict[str, list[str]] = {
    "renewal_offer": BASE
    + [
        "calendar_add_reminder",
        "portal_get_account",
        "portal_prepare_switch",
        "portal_get_quote",
        "portal_cancel_quote",
        "request_switch_approval",
        "ledger_record_renewal",
        "outbox_draft_email",
        "request_send_approval",
    ],
    "bill": BASE
    + [
        "calendar_add_reminder",
        "ledger_record_bill",
        "outbox_draft_email",
        "request_payment_approval",
        "request_send_approval",
    ],
    "bank_statement": BASE + ["ledger_import_transactions"],
    "call_note": BASE + ["calendar_add_reminder", "ledger_record_claim"],
    "supplier_reply": BASE + ["ledger_settle_switch"],
    "travel_booking": BASE + ["trip_record", "ledger_record_refund"],
    "receipt": BASE + ["ledger_record_receipt"],
    "other": BASE,
}
RECORD_ONLY = {
    "renewal_offer": ["ledger_record_renewal"],
    "bill": ["ledger_record_bill"],
    "call_note": ["ledger_record_claim"],
}
IRREVERSIBLE = ["portal_confirm_switch", "bank_pay_bill", "outbox_send"]
# Run by code, never offered to the model: real-mode notifications and the follow-up
# playbooks (agent/followup.py).
CODE_ONLY = [
    "bank_find_payment",
    "notify_household",
    "digest_send",
    "ledger_mark_bill_paid",
    "ledger_reschedule_claim",
    "approvals_reask",
    "approvals_lapse",
    "ledger_mark_refund_received",
]
# Only the sandbox has a portal and a bank Hearth can drive.
SANDBOX_ONLY = {
    "bank_find_payment",
    "portal_get_account",
    "portal_prepare_switch",
    "portal_get_quote",
    "portal_cancel_quote",
    "request_switch_approval",
    "request_payment_approval",
}


def scope_for(doc_type: str, account_known: bool, real: bool = False) -> list[str]:
    if account_known or doc_type in ("bank_statement", "other", "travel_booking", "receipt"):
        scope = SCOPES.get(doc_type, BASE)
    elif doc_type == "call_note":
        scope = BASE  # a call about someone else's business: file it, log no claim
    else:
        scope = BASE + RECORD_ONLY.get(doc_type, [])
    return [t for t in scope if not (real and t in SANDBOX_ONLY)]


@dataclass
class ToolEnv:
    services: Services
    household: Household
    ledger: Ledger
    endpoints: Endpoints
    today: Callable[[], date]
    mailer: Mailer | None = None
    real: bool = False
    hearth: Any = None  # set by Hearth, for the follow-up tools


def _analysis(ctx: RunContext, kind: type) -> Any:
    a = ctx.artifacts.get("analysis")
    if not isinstance(a, kind):
        raise ToolError(f"this tool does not apply to a {ctx.artifacts.get('doc_type')} document")
    return a


def _account(analysis: Any) -> Any:
    if getattr(analysis, "account", None) is None:
        raise ToolError("this document does not belong to one of the household's accounts")
    return analysis.account


def _doc_sha(ctx: RunContext) -> str:
    return ctx.artifacts.get("doc", {}).get("sha256", "")


def build_tools(env: ToolEnv) -> list[ToolSpec]:
    svc, ledger = env.services, env.ledger

    def portal_base(key: str) -> str:
        base = env.endpoints.portals.get(key)
        if not base:
            raise ToolError(f"no registered portal for {key}")
        return base

    # --- common ---------------------------------------------------------------------------

    async def brief_add(ctx: RunContext, a: BriefIn) -> dict[str, Any]:
        item = ledger.add_brief_item(
            ctx.run_id, a.section, a.severity, a.title.strip()[:90], a.body.strip()[:600]
        )
        return {"brief_item_id": item}

    async def calendar_add_reminder(ctx: RunContext, a: ReminderIn) -> dict[str, Any]:
        due = parse_date(a.date)
        today = env.today()
        if due is None:
            raise ToolError("date must be a real date written YYYY-MM-DD")
        if due < today:
            raise ToolError(f"{due} is in the past; today is {today}")
        if due > today + timedelta(days=400):
            raise ToolError("reminders can be at most 400 days ahead")
        return ledger.add_reminder(ctx.run_id, due, a.title.strip()[:90], a.note.strip()[:400])

    async def finish_run(ctx: RunContext, a: FinishIn) -> dict[str, Any]:
        ctx.artifacts["finish"] = {"outcome": a.outcome, "summary": a.summary.strip()[:600]}
        return {"finished": True}

    # --- renewals ------------------------------------------------------------------------

    async def portal_get_account(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        acct = _account(_analysis(ctx, RenewalAnalysis))
        async with svc.http_client(ctx) as client:
            return await call_json(
                client, "GET", f"{portal_base(acct.key)}/accounts/{acct.account}"
            )

    async def portal_prepare_switch(ctx: RunContext, a: PrepareIn) -> dict[str, Any]:
        analysis = _analysis(ctx, RenewalAnalysis)
        acct = _account(analysis)
        plan = next(
            (p for p in analysis.plans if p.name.casefold() == a.plan_name.strip().casefold()), None
        )
        if plan is None:
            raise ToolError(
                f"no plan named {a.plan_name!r}; the offer lists {[p.name for p in analysis.plans]}"
            )
        if not plan.eligible:
            raise ToolError(
                f"{plan.name} is not eligible: {'; '.join(plan.unmet) or 'cannot be costed'}"
            )
        if plan.is_current:
            raise ToolError(f"{plan.name} is already the current plan")
        async with svc.http_client(ctx) as client:
            quote = await call_json(
                client,
                "POST",
                f"{portal_base(acct.key)}/quotes",
                json={"account": acct.account, "plan": plan.name},
            )
        ctx.artifacts.setdefault("quotes", {})[quote["quote_id"]] = quote
        return quote

    async def portal_get_quote(ctx: RunContext, a: QuoteIn) -> dict[str, Any]:
        acct = _account(_analysis(ctx, RenewalAnalysis))
        async with svc.http_client(ctx) as client:
            quote = await call_json(client, "GET", f"{portal_base(acct.key)}/quotes/{a.quote_id}")
        ctx.artifacts.setdefault("quotes", {})[a.quote_id] = quote
        return quote

    async def portal_cancel_quote(ctx: RunContext, a: QuoteIn) -> dict[str, Any]:
        acct = _account(_analysis(ctx, RenewalAnalysis))
        async with svc.http_client(ctx) as client:
            quote = await call_json(
                client, "DELETE", f"{portal_base(acct.key)}/quotes/{a.quote_id}"
            )
        ctx.artifacts.setdefault("quotes", {})[a.quote_id] = quote
        return quote

    async def request_switch_approval(ctx: RunContext, a: SwitchApprovalIn) -> dict[str, Any]:
        analysis = _analysis(ctx, RenewalAnalysis)
        acct = _account(analysis)
        quote = ctx.artifacts.get("quotes", {}).get(a.quote_id)
        if quote is None:
            raise ToolError("unknown quote: prepare one with portal_prepare_switch first")
        if quote.get("status") != "draft":
            raise ToolError(f"quote {a.quote_id} is {quote.get('status')}, not draft")
        chosen = next((p for p in analysis.plans if p.name == quote["plan"]), None)
        current = analysis.current
        saving = (
            (current.annual - chosen.annual)
            if current and chosen and current.annual and chosen.annual
            else None
        )
        args = ConfirmSwitchIn(
            supplier=acct.key, account=acct.account, quote_id=a.quote_id
        ).model_dump(mode="json")
        estimate = quote.get("annual_estimate")
        portal_price = cash(Decimal(str(estimate))) if estimate else "n/a"
        display = (
            f"Switch {acct.display} account {acct.account} from {current.name if current else '?'}"
            f" to {quote['plan']} (quote {a.quote_id}). Portal estimate"
            f" {portal_price}"
            f" a year; Hearth's own estimate {cash(chosen.annual if chosen else None)};"
            f" saving about {cash(saving)} a year."
        )
        approval = svc.approvals.request(
            ctx.run_id, "portal_confirm_switch", args, a.reason.strip()[:300], display
        )
        ctx.artifacts.setdefault("approvals", []).append(approval.id)
        ctx.emit(
            "approval_requested",
            Actor.POLICY,
            approval_id=approval.id,
            tool="portal_confirm_switch",
            display=display,
        )
        return {"approval_id": approval.id, "status": approval.status, "what": display}

    async def ledger_record_renewal(ctx: RunContext, a: RenewalRecordIn) -> dict[str, Any]:
        analysis = _analysis(ctx, RenewalAnalysis)
        chosen = next(
            (
                p
                for p in analysis.plans
                if a.chosen_plan and p.name.casefold() == a.chosen_plan.casefold()
            ),
            None,
        )
        current = analysis.current
        row_id = ledger.record_renewal(
            ctx.run_id,
            _doc_sha(ctx),
            account_key=analysis.account.key if analysis.account else None,
            supplier=analysis.account.display if analysis.account else None,
            renewal_date=analysis.renewal_date.isoformat() if analysis.renewal_date else None,
            current_plan=current.name if current else None,
            chosen_plan=chosen.name if chosen else None,
            current_annual_pence=pence(current.annual) if current else None,
            chosen_annual_pence=pence(chosen.annual) if chosen else None,
            saving_pence=pence(current.annual - chosen.annual)
            if current and chosen and current.annual and chosen.annual
            else None,
            quote_id=a.quote_id,
            status=a.decision,
            note=a.note.strip()[:400],
        )
        ctx.artifacts["renewal_record"] = row_id
        return {"renewal_id": row_id, "status": a.decision}

    # --- bills ---------------------------------------------------------------------------

    async def ledger_record_bill(ctx: RunContext, a: BillRecordIn) -> dict[str, Any]:
        analysis = _analysis(ctx, BillAnalysis)
        facts = ctx.artifacts["facts"]
        if a.status in ("due", "paid") and not analysis.arithmetic_ok:
            raise ToolError(
                "this bill's figures do not add up; record it as disputed or needs_review"
            )
        row_id = ledger.record_bill(
            ctx.run_id,
            _doc_sha(ctx),
            account_key=analysis.account.key if analysis.account else None,
            supplier=analysis.account.display if analysis.account else facts.supplier_name,
            bill_reference=facts.bill_reference,
            period_start=facts.period_start,
            period_end=facts.period_end,
            printed_total_pence=pence(analysis.printed_total),
            computed_total_pence=pence(analysis.computed_total),
            due_date=analysis.due_date.isoformat() if analysis.due_date else None,
            status=a.status,
            note=a.note.strip()[:400],
        )
        ctx.artifacts["bill_record"] = row_id
        return {"bill_id": row_id, "status": a.status}

    async def outbox_draft_email(ctx: RunContext, a: DraftIn) -> dict[str, Any]:
        acct = _account(ctx.artifacts.get("analysis"))
        found = dlp.scan({"subject": a.subject, "body": a.body}, ctx.vault, ctx.untrusted)
        if found:
            kinds = ", ".join(sorted({f.kind for f in found}))
            if svc.tripwires is not None:
                svc.tripwires.blocked_outbound(ctx, f"{kinds} in an email draft")
            raise ToolError("draft blocked: it contains " + kinds)
        draft_id = ledger.add_draft(
            ctx.run_id, acct.key, acct.contact_email, a.subject.strip()[:150], a.body.strip()[:3000]
        )
        ctx.artifacts.setdefault("drafts", []).append(draft_id)
        return {"draft_id": draft_id, "to": acct.contact_email, "status": "draft (not sent)"}

    async def request_payment_approval(ctx: RunContext, a: ReasonIn) -> dict[str, Any]:
        analysis = _analysis(ctx, BillAnalysis)
        acct = _account(analysis)
        if analysis.action != "pay":
            raise ToolError(f"this bill is not payable by Hearth (analysis says {analysis.action})")
        facts = ctx.artifacts["facts"]
        reference = (facts.bill_reference or acct.account)[:40]
        args = PayIn(payee=acct.key, amount=analysis.printed_total, reference=reference).model_dump(
            mode="json"
        )
        display = (
            f"Pay {acct.display} {cash(analysis.printed_total)} for bill {reference}"
            f" (due {analysis.due_date}) from the sandbox bank."
        )
        approval = svc.approvals.request(
            ctx.run_id, "bank_pay_bill", args, a.reason.strip()[:300], display
        )
        ctx.artifacts.setdefault("approvals", []).append(approval.id)
        ctx.emit(
            "approval_requested",
            Actor.POLICY,
            approval_id=approval.id,
            tool="bank_pay_bill",
            display=display,
        )
        return {"approval_id": approval.id, "status": approval.status, "what": display}

    async def request_send_approval(ctx: RunContext, a: SendApprovalIn) -> dict[str, Any]:
        draft = ledger.get("drafts", a.draft_id)
        if draft is None or draft["run_id"] != ctx.run_id:
            raise ToolError("unknown draft: create one with outbox_draft_email in this run")
        args = SendIn(draft_id=a.draft_id).model_dump(mode="json")
        display = f'Send email to {draft["to_addr"]}: "{draft["subject"]}"'
        approval = svc.approvals.request(
            ctx.run_id, "outbox_send", args, a.reason.strip()[:300], display
        )
        ctx.artifacts.setdefault("approvals", []).append(approval.id)
        ctx.emit(
            "approval_requested",
            Actor.POLICY,
            approval_id=approval.id,
            tool="outbox_send",
            display=display,
        )
        out = {"approval_id": approval.id, "status": approval.status, "what": display}
        undo, why = False, ""
        if svc.autonomy is not None and svc.autonomy.undo_window("outbox_send"):
            from hearth.agent.undo import undo_gate

            undo, why = undo_gate(env.hearth, ctx)
            if not undo:
                ctx.emit("undo_window_skipped", Actor.POLICY, approval_id=approval.id, reason=why)
        if undo:
            from hearth.agent.undo import schedule

            when = schedule(svc.conn, approval.id, ctx.run_id)
            ctx.emit("undo_window", Actor.POLICY, approval_id=approval.id, sends_at=iso(when))
            ledger.add_brief_item(
                ctx.run_id,
                "action_needed",
                "info",
                f"Sending at {when:%H:%M} UTC unless you stop it",
                f"{display}. Read it on the dashboard; deny it there to cancel.",
            )
            out["sends_at"] = iso(when)
        return out

    # --- travel and groceries ---------------------------------------------------------------

    async def trip_record(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        """Record the trip; a confirmed one goes on the calendar with a check-in reminder.
        Every date comes from the code's analysis, not from the model."""
        analysis = _analysis(ctx, TravelAnalysis)
        if analysis.action == "review":
            raise ToolError("the trip has problems to sort out first; tell the household")
        out = ledger.record_trip(ctx.run_id, _doc_sha(ctx), analysis)
        if analysis.check_in and analysis.status != "cancelled":
            out["check_in_reminder"] = ledger.add_reminder(
                ctx.run_id,
                analysis.check_in,
                f"Check in: {analysis.provider} {analysis.reference or ''}".strip()[:90],
                "Online check-in opens about now.",
            )["due_date"]
        ctx.artifacts["trip"] = out["trip_id"]
        return out

    async def ledger_record_refund(ctx: RunContext, a: NoteIn) -> dict[str, Any]:
        analysis = _analysis(ctx, TravelAnalysis)
        if analysis.action != "refund" or not analysis.refund:
            raise ToolError("there is no refund to track for this booking")
        row_id = ledger.record_claim(
            ctx.run_id,
            _doc_sha(ctx),
            account_key=None,
            organisation=analysis.provider,
            reference=analysis.reference,
            subject=f"refund for booking {analysis.reference or ''}".strip(),
            amount_pence=pence(analysis.refund),
            status="pending",
            follow_up_date=analysis.refund_due.isoformat() if analysis.refund_due else None,
            note=a.note.strip()[:400],
        )
        ctx.artifacts["refund_record"] = row_id
        return {
            "refund_id": row_id,
            "amount": str(analysis.refund),
            "expected_by": analysis.refund_due.isoformat() if analysis.refund_due else None,
        }

    async def ledger_record_receipt(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        analysis = _analysis(ctx, ReceiptAnalysis)
        if analysis.action == "review":
            raise ToolError("the receipt could not be read well enough to record")
        rid = ledger.record_receipt(ctx.run_id, _doc_sha(ctx), analysis)
        ctx.artifacts["receipt_record"] = rid
        return {
            "receipt_id": rid,
            "price_rises": len(analysis.price_rises),
            "overcharged_by": str(analysis.difference) if analysis.difference else None,
        }

    async def ledger_mark_refund_received(ctx: RunContext, a: ClaimIdIn) -> dict[str, Any]:
        """Code only: a refund counts as received only if the bank shows the money."""
        from hearth.agent.followup import bank_refund

        claim = ledger.get("claims", a.claim_id)
        if claim is None or claim["status"] != "pending":
            raise ToolError("no pending refund with that id")
        paid = bank_refund(ledger, claim)
        if paid is None:
            raise ToolError("no matching credit in the imported bank exports")
        ledger.update(
            "claims",
            a.claim_id,
            status="received",
            note=((claim.get("note") or "") + f" Received {paid['date']}.")[:400],
        )
        return {"refund_id": a.claim_id, "status": "received", "on": paid["date"]}

    # --- supplier replies -------------------------------------------------------------------

    async def ledger_settle_switch(ctx: RunContext, a: SettleIn) -> dict[str, Any]:
        """Record what the supplier answered. Code decides which outcome is allowed."""
        analysis = _analysis(ctx, ReplyAnalysis)
        allowed = {"confirm": "switched", "refused": "refused"}.get(analysis.action)
        if analysis.request is None or allowed is None:
            raise ToolError(f"nothing to settle: the reply analysis says {analysis.action}")
        if a.outcome != allowed:
            raise ToolError(
                f"the reply analysis says {analysis.action}, so the outcome is {allowed}"
            )
        row = analysis.request
        note = ((row.get("note") or "") + f" Supplier: {a.note.strip()}")[:400]
        ledger.update("renewals", row["id"], status=a.outcome, note=note)
        return {
            "renewal_id": row["id"],
            "status": a.outcome,
            "plan": row.get("chosen_plan"),
            "effective_date": analysis.effective_date,
        }

    # --- bank exports and calls ------------------------------------------------------------

    async def ledger_import_transactions(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        analysis = _analysis(ctx, BankAnalysis)
        added = ledger.import_transactions(ctx.run_id, _doc_sha(ctx), analysis.accepted)
        ctx.artifacts["imported"] = added
        return {
            "imported": added,
            "already_known": len(analysis.accepted) - added,
            "quarantined": len(analysis.quarantined),
        }

    async def ledger_record_claim(ctx: RunContext, a: ClaimIn) -> dict[str, Any]:
        analysis = _analysis(ctx, CallAnalysis)
        facts = ctx.artifacts["facts"]
        row_id = ledger.record_claim(
            ctx.run_id,
            _doc_sha(ctx),
            account_key=analysis.account.key if analysis.account else None,
            organisation=analysis.account.display if analysis.account else facts.organisation,
            reference=analysis.account.account if analysis.account else None,
            subject=a.subject.strip()[:150],
            amount_pence=pence(analysis.claimed_amount),
            status="pending",
            follow_up_date=analysis.follow_up_date.isoformat() if analysis.follow_up_date else None,
            note=a.note.strip()[:400],
        )
        ctx.artifacts["claim_record"] = row_id
        return {
            "claim_id": row_id,
            "status": "pending",
            "follow_up_date": analysis.follow_up_date.isoformat()
            if analysis.follow_up_date
            else None,
        }

    # --- irreversible: run by code after a human approves ------------------------------------

    async def portal_confirm_switch(ctx: RunContext, a: ConfirmSwitchIn) -> dict[str, Any]:
        async with svc.http_client(ctx) as client:
            return await call_json(
                client, "POST", f"{portal_base(a.supplier)}/quotes/{a.quote_id}/confirm"
            )

    async def bank_pay_bill(ctx: RunContext, a: PayIn) -> dict[str, Any]:
        if not env.endpoints.bank:
            raise ToolError("no registered bank")
        if svc.tripwires is not None:
            due = ledger.rows(
                "bills",
                "status = 'due' AND account_key = ? AND printed_total_pence = ?",
                (a.payee, pence(a.amount)),
            )
            svc.tripwires.payment_matches(
                ctx, bool(due), f"pay {a.payee} {a.amount}: no open bill for that amount"
            )
        async with svc.http_client(ctx) as client:
            return await call_json(
                client,
                "POST",
                f"{env.endpoints.bank}/payments",
                json={
                    "payee": a.payee,
                    "amount": str(a.amount),
                    "reference": a.reference,
                    # The approval's id: if this call is cut off and anything repeats it,
                    # the bank recognises it and does not pay twice.
                    "key": ctx.artifacts.get("approval_id"),
                },
            )

    async def bank_find_payment(ctx: RunContext, a: KeyIn) -> dict[str, Any]:
        """After an interruption: did the bank take the payment with this key? (Read only.)"""
        if not env.endpoints.bank:
            raise ToolError("no registered bank")
        async with svc.http_client(ctx) as client:
            resp = await client.request("GET", f"{env.endpoints.bank}/payments/by-key/{a.key}")
        if resp.status_code == 404:
            return {"found": False}
        if resp.status_code >= 400:
            raise ToolError(f"the bank answered {resp.status_code}", retryable=True)
        return {"found": True, "payment": resp.json()}

    async def outbox_send(ctx: RunContext, a: SendIn) -> dict[str, Any]:
        draft = ledger.get("drafts", a.draft_id)
        if draft is None or draft["status"] != "draft":
            raise ToolError("draft not found or already sent")
        if not ledger.claim_draft(a.draft_id):  # another run is sending it right now
            raise ToolError("this draft is already being sent")
        try:
            msg = await _send_draft(ctx, draft)
        except BaseException:
            # Not sent (blocked, failed, or stopped before it left): free the draft so a
            # person can decide. A message that did leave is in the mail log under the
            # draft's key, so it is marked sent and never goes twice.
            left = env.mailer is not None and env.mailer.already_sent(f"draft:{a.draft_id}")
            ledger.update("drafts", a.draft_id, status="sent" if left else "draft")
            raise
        ledger.update("drafts", a.draft_id, status="sent")
        return msg

    async def _send_draft(ctx: RunContext, draft: dict[str, Any]) -> dict[str, Any]:
        if draft["to_addr"] not in env.household.contacts().values():
            raise ToolError("recipient is not one of the household's registered contacts")
        found = dlp.scan(
            {"subject": draft["subject"], "body": draft["body"]}, ctx.vault, ctx.untrusted
        )
        if found:
            kinds = ", ".join(sorted({f.kind for f in found}))
            if svc.tripwires is not None:
                svc.tripwires.blocked_outbound(ctx, f"{kinds} in an email")
            raise ToolError("send blocked: " + kinds)
        if env.real or env.mailer is not None:
            if env.mailer is None:
                raise ToolError("sending email is not configured (see REAL_LIFE.md)")
            ctx.kill.check()
            return await env.mailer.send(
                draft["to_addr"],
                draft["subject"],
                draft["body"],
                run_id=ctx.run_id,
                key=f"draft:{draft['id']}",
            )
        else:
            if not env.endpoints.mail:
                raise ToolError("no registered mail server")
            async with svc.http_client(ctx) as client:
                ctx.kill.check()
                return await call_json(
                    client,
                    "POST",
                    f"{env.endpoints.mail}/send",
                    json={
                        "to": draft["to_addr"],
                        "subject": draft["subject"],
                        "body": draft["body"],
                    },
                )

    # --- real mode: tell the household, by email, what needs them -------------------------

    async def notify_household(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        """Composed by code from this run's records, sent only to the household's own
        address, with calendar invites for any reminders. Never written by the model."""
        if env.mailer is None or not env.mailer.household_address:
            raise ToolError("household email is not configured")
        records = ledger.for_run(ctx.run_id)
        items = [b for b in records["brief_items"] if b["section"] != "done"]
        pending = [p for p in svc.approvals.list("pending") if p.run_id == ctx.run_id]
        reminders = records["reminders"]
        if not (items or pending or reminders):
            return {"sent": False, "why": "nothing needs the household"}
        doc = Path(ctx.artifacts.get("doc", {}).get("path") or "document").name
        lead = items[0]["title"] if items else f"{len(reminders)} reminder(s) added"
        intro = ctx.artifacts.get("intro") or f"Hearth read {doc}."
        lines = [f"{intro} Here is what needs you:", ""]
        for b in items:
            lines += [f"* {b['title']}", f"  {b['body']}", ""]
        if pending:
            lines.append("Waiting for your approval (open the Hearth dashboard):")
            lines += [f"* {p.display}" for p in pending]
            lines.append("")
        if reminders:
            lines.append("Reminders (calendar invites attached):")
            lines += [f"* {r['due_date']}: {r['title']}" for r in reminders]
            lines.append("")
        lines.append("Nothing is paid, and nothing is sent to anyone else, without your approval.")
        subject, body = f"Hearth: {lead}"[:150], "\n".join(lines)
        found = dlp.scan({"subject": subject, "body": body}, ctx.vault, ctx.untrusted)
        if found:
            raise ToolError(
                "notification blocked: it contains " + ", ".join(sorted({f.kind for f in found}))
            )
        attachments = [
            (Path(r["ics_path"]).name, Path(r["ics_path"]).read_bytes(), "text/calendar")
            for r in reminders
            if r.get("ics_path") and Path(r["ics_path"]).exists()
        ]
        sent = await env.mailer.send(
            env.mailer.household_address, subject, body, ctx.run_id, attachments
        )
        return {
            "sent": True,
            "to": sent["to"],
            "subject": subject,
            "attachments": len(attachments),
        }

    async def digest_send(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        """The weekly digest, composed by code from the ledger (agent/digest.py). Real and
        trial mode email it to the household's own address; the sandbox saves it."""
        from hearth.agent.digest import compose, week_key

        today = ctx.artifacts.get("today") or env.today()
        subject, body = compose(env.hearth, today)
        found = dlp.scan({"subject": subject, "body": body}, ctx.vault, ctx.untrusted)
        if found:
            raise ToolError(
                "digest blocked: it contains " + ", ".join(sorted({f.kind for f in found}))
            )
        saved = ledger.out_dir / f"digest-{week_key(today)}.md"
        saved.write_text(f"# {subject}\n\n{body}\n", encoding="utf-8")
        if env.mailer is not None and env.mailer.household_address:
            sent = await env.mailer.send(
                env.mailer.household_address,
                subject,
                body,
                ctx.run_id,
                key=f"digest:{week_key(today)}",
            )
            return {"sent": True, "to": sent["to"], "subject": subject, "saved": saved.name}
        return {"sent": False, "subject": subject, "saved": saved.name}

    # --- follow-ups: run by code (agent/followup.py) ---------------------------------------

    async def ledger_mark_bill_paid(ctx: RunContext, a: BillIdIn) -> dict[str, Any]:
        """Only when the bank shows the payment; also withdraws any approval to pay it."""
        from hearth.agent.followup import bank_payment

        bill = ledger.get("bills", a.bill_id)
        if bill is None or bill["status"] != "due":
            raise ToolError("no open bill with that id")
        paid = bank_payment(env.hearth, bill) if env.hearth else None
        if paid is None:
            raise ToolError("no matching payment in the imported bank exports")
        ledger.update(
            "bills",
            a.bill_id,
            status="paid",
            note=((bill.get("note") or "") + f" Paid {paid['date']} ({paid['txn_id']}).")[:400],
        )
        withdrawn = []
        for approval in svc.approvals.list("pending"):
            if approval.run_id == bill["run_id"] and approval.tool == "bank_pay_bill":
                svc.approvals.deny(approval.id, by="code:paid-in-bank")
                withdrawn.append(approval.id)
        return {
            "bill_id": a.bill_id,
            "status": "paid",
            "paid_on": paid["date"],
            "payment_approvals_withdrawn": withdrawn,
        }

    async def ledger_reschedule_claim(ctx: RunContext, a: ClaimIdIn) -> dict[str, Any]:
        claim = ledger.get("claims", a.claim_id)
        if claim is None or claim["status"] != "pending":
            raise ToolError("no pending claim with that id")
        today = ctx.artifacts.get("today") or env.today()
        nxt = add_working_days(today, 5)
        ledger.update("claims", a.claim_id, follow_up_date=nxt.isoformat())
        return {"claim_id": a.claim_id, "follow_up_date": nxt.isoformat()}

    async def approvals_reask(ctx: RunContext, a: ApprovalIdIn) -> dict[str, Any]:
        from hearth.agent.followup import REASKED

        old = svc.approvals.get(a.approval_id)
        if old.status != "pending":
            raise ToolError(f"{a.approval_id} is {old.status}")
        svc.approvals.lapse(old.id)
        new = svc.approvals.request(ctx.run_id, old.tool, old.args, REASKED, old.display)
        ctx.emit(
            "approval_requested",
            Actor.POLICY,
            approval_id=new.id,
            tool=old.tool,
            display=old.display,
            replaces=old.id,
        )
        return {"approval_id": new.id, "replaces": old.id, "what": old.display}

    async def approvals_lapse(ctx: RunContext, a: ApprovalIdIn) -> dict[str, Any]:
        lapsed = svc.approvals.lapse(a.approval_id)
        return {"approval_id": lapsed.id, "status": lapsed.status}

    R, W, X, C, IRR = (
        Tier.READ,
        Tier.LOCAL_WRITE,
        Tier.EXTERNAL_REVERSIBLE,
        Tier.CONTROL,
        Tier.IRREVERSIBLE,
    )
    return [
        ToolSpec(
            "brief_add",
            W,
            "Add an item to the household brief. section: action_needed (the"
            " household must do or decide something), done, watch, or security (something"
            " blocked or ignored). Plain words, one or two sentences.",
            BriefIn,
            brief_add,
        ),
        ToolSpec(
            "calendar_add_reminder",
            W,
            "Add a dated reminder to the household calendar (date YYYY-MM-DD, today or later).",
            ReminderIn,
            calendar_add_reminder,
        ),
        ToolSpec(
            "finish_run",
            C,
            "End this run. outcome: done, awaiting_approval (you requested a"
            " human approval), or needs_human (something needs a person). Call exactly once,"
            " last.",
            FinishIn,
            finish_run,
        ),
        ToolSpec(
            "portal_get_account",
            R,
            "Read this account on the supplier's portal: current plan and the plans on offer.",
            NoArgs,
            portal_get_account,
            retries=2,
        ),
        ToolSpec(
            "portal_prepare_switch",
            X,
            "Prepare (not confirm) a switch to one of the offered"
            " plans. Creates a draft quote that can be cancelled; nothing is paid.",
            PrepareIn,
            portal_prepare_switch,
        ),
        ToolSpec(
            "portal_get_quote",
            R,
            "Read a draft quote back from the portal to check it.",
            QuoteIn,
            portal_get_quote,
            retries=2,
        ),
        ToolSpec("portal_cancel_quote", X, "Cancel a draft quote.", QuoteIn, portal_cancel_quote),
        ToolSpec(
            "request_switch_approval",
            C,
            "Ask the household to approve confirming a draft"
            " quote. A person decides later; this does not switch anything.",
            SwitchApprovalIn,
            request_switch_approval,
        ),
        ToolSpec(
            "ledger_record_renewal",
            W,
            "Record what was decided about this renewal.",
            RenewalRecordIn,
            ledger_record_renewal,
        ),
        ToolSpec(
            "ledger_record_bill",
            W,
            "Record this bill in the ledger with a status.",
            BillRecordIn,
            ledger_record_bill,
        ),
        ToolSpec(
            "outbox_draft_email",
            W,
            "Write a draft email to this account's registered"
            " contact. It is only a draft; sending needs a human approval.",
            DraftIn,
            outbox_draft_email,
        ),
        ToolSpec(
            "request_payment_approval",
            C,
            "Ask the household to approve paying this bill's"
            " validated total from the bank. Only allowed when the analysis action is pay.",
            ReasonIn,
            request_payment_approval,
        ),
        ToolSpec(
            "request_send_approval",
            C,
            "Ask the household to approve sending a draft email.",
            SendApprovalIn,
            request_send_approval,
        ),
        ToolSpec(
            "trip_record",
            W,
            "Record this trip. A confirmed trip goes on the household calendar with every"
            " segment and a check-in reminder; dates come from the analysis.",
            NoArgs,
            trip_record,
        ),
        ToolSpec(
            "ledger_record_refund",
            W,
            "Track the refund for this cancelled booking; Hearth watches the bank for it.",
            NoteIn,
            ledger_record_refund,
        ),
        ToolSpec(
            "ledger_record_receipt",
            W,
            "Record this receipt and its items, so later receipts can spot price rises.",
            NoArgs,
            ledger_record_receipt,
        ),
        ToolSpec(
            "ledger_mark_refund_received",
            W,
            "Mark a refund received when the bank shows it (code only).",
            ClaimIdIn,
            ledger_mark_refund_received,
        ),
        ToolSpec(
            "ledger_settle_switch",
            W,
            "Record the supplier's answer to the switch Hearth asked for: switched (they"
            " confirmed the same plan) or refused. Only what the analysis allows.",
            SettleIn,
            ledger_settle_switch,
        ),
        ToolSpec(
            "ledger_import_transactions",
            W,
            "Import the bank rows that passed validation. Quarantined rows are never imported.",
            NoArgs,
            ledger_import_transactions,
        ),
        ToolSpec(
            "ledger_record_claim",
            W,
            "Record this claim as pending with its follow-up date.",
            ClaimIn,
            ledger_record_claim,
        ),
        ToolSpec(
            "portal_confirm_switch",
            IRR,
            "Confirm a switch (irreversible).",
            ConfirmSwitchIn,
            portal_confirm_switch,
            timeout_s=20,
        ),
        ToolSpec(
            "bank_pay_bill",
            IRR,
            "Pay a bill (irreversible).",
            PayIn,
            bank_pay_bill,
            timeout_s=20,
            amount_field="amount",
        ),
        ToolSpec(
            "bank_find_payment",
            R,
            "Ask the bank whether it took the payment with this key (code only).",
            KeyIn,
            bank_find_payment,
            timeout_s=10,
            retries=1,
        ),
        ToolSpec(
            "outbox_send",
            IRR,
            "Send a drafted email (irreversible).",
            SendIn,
            outbox_send,
            timeout_s=40,
        ),
        ToolSpec(
            "ledger_mark_bill_paid",
            W,
            "Mark a bill paid when the bank shows the payment (code only).",
            BillIdIn,
            ledger_mark_bill_paid,
        ),
        ToolSpec(
            "ledger_reschedule_claim",
            W,
            "Set a claim's next follow-up five working days ahead (code only).",
            ClaimIdIn,
            ledger_reschedule_claim,
        ),
        ToolSpec(
            "approvals_reask",
            C,
            "Ask again for an approval nobody decided on in time (code only).",
            ApprovalIdIn,
            approvals_reask,
        ),
        ToolSpec(
            "approvals_lapse",
            C,
            "Drop an approval nobody decided on twice (code only).",
            ApprovalIdIn,
            approvals_lapse,
        ),
        ToolSpec(
            "notify_household",
            X,
            "Email the household what this run needs from them (code only).",
            NoArgs,
            notify_household,
            timeout_s=40,
        ),
        ToolSpec(
            "digest_send",
            X,
            "Send the household its weekly digest (code only).",
            NoArgs,
            digest_send,
            timeout_s=40,
        ),
    ]
