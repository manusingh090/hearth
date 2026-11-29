"""Recording facts in the ledger: renewals, bills, switches settled, bank rows, claims."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hearth.ledger import pence
from hearth.policy.tiers import Tier
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv, analysis_of, doc_sha
from hearth.tools.inputs import (
    BillRecordIn,
    ClaimIn,
    NoArgs,
    RenewalRecordIn,
    SettleIn,
)
from hearth.validate.bank import BankAnalysis
from hearth.validate.bill import BillAnalysis
from hearth.validate.call import CallAnalysis
from hearth.validate.renewal import RenewalAnalysis
from hearth.validate.reply import ReplyAnalysis

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    ledger = env.ledger
    W = Tier.LOCAL_WRITE

    async def ledger_record_renewal(ctx: RunContext, a: RenewalRecordIn) -> dict[str, Any]:
        analysis = analysis_of(ctx, RenewalAnalysis)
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
            doc_sha(ctx),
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

    async def ledger_record_bill(ctx: RunContext, a: BillRecordIn) -> dict[str, Any]:
        analysis = analysis_of(ctx, BillAnalysis)
        facts = ctx.artifacts["facts"]
        # The status follows code's decision: due only for a bill Hearth may pay or remind
        # about, paid only for one already paid; anything code doubted is not "due".
        allowed = {"pay": {"due"}, "remind": {"due"}, "already_paid": {"paid"}}
        if a.status in ("due", "paid") and a.status not in allowed.get(analysis.action, set()):
            raise ToolError(
                f"code decided '{analysis.action}' for this bill: record it as"
                " disputed or needs_review"
            )
        # Once per document and bill reference, however many times the plan is revised.
        for row in ledger.rows("bills", "doc_sha256 = ?", (doc_sha(ctx),)):
            if row.get("bill_reference") == facts.bill_reference:
                ctx.artifacts["bill_record"] = row["id"]
                return {"bill_id": row["id"], "status": row["status"], "already_recorded": True}
        row_id = ledger.record_bill(
            ctx.run_id,
            doc_sha(ctx),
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
        if a.status == "paid" and analysis.paid_by:  # that bank debit now pays this bill only
            ledger.use_payment(analysis.paid_by[0], row_id)
        return {"bill_id": row_id, "status": a.status}

    async def ledger_settle_switch(ctx: RunContext, a: SettleIn) -> dict[str, Any]:
        """Record what the supplier answered. Code decides which outcome is allowed."""
        analysis = analysis_of(ctx, ReplyAnalysis)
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

    async def ledger_import_transactions(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        analysis = analysis_of(ctx, BankAnalysis)
        added = ledger.import_transactions(ctx.run_id, doc_sha(ctx), analysis.accepted)
        ctx.artifacts["imported"] = added
        return {
            "imported": added,
            "already_known": len(analysis.accepted) - added,
            "quarantined": len(analysis.quarantined),
        }

    async def ledger_record_claim(ctx: RunContext, a: ClaimIn) -> dict[str, Any]:
        analysis = analysis_of(ctx, CallAnalysis)
        facts = ctx.artifacts["facts"]
        row_id = ledger.record_claim(
            ctx.run_id,
            doc_sha(ctx),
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

    return [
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
    ]
