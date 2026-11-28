"""Travel bookings and grocery receipts: trips, refunds, receipts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hearth.ledger import pence
from hearth.policy.tiers import Tier
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv, analysis_of, doc_sha
from hearth.tools.inputs import (
    ClaimIdIn,
    NoArgs,
    NoteIn,
)
from hearth.validate.receipt import ReceiptAnalysis
from hearth.validate.travel import TravelAnalysis

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    ledger = env.ledger
    W = Tier.LOCAL_WRITE

    async def trip_record(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        """Record the trip; a confirmed one goes on the calendar with a check-in reminder.
        Every date comes from the code's analysis, not from the model."""
        analysis = analysis_of(ctx, TravelAnalysis)
        if analysis.action == "review":
            raise ToolError("the trip has problems to sort out first; tell the household")
        out = ledger.record_trip(ctx.run_id, doc_sha(ctx), analysis)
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
        analysis = analysis_of(ctx, TravelAnalysis)
        if analysis.action != "refund" or not analysis.refund:
            raise ToolError("there is no refund to track for this booking")
        row_id = ledger.record_claim(
            ctx.run_id,
            doc_sha(ctx),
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
        analysis = analysis_of(ctx, ReceiptAnalysis)
        if analysis.action == "review":
            raise ToolError("the receipt could not be read well enough to record")
        rid = ledger.record_receipt(ctx.run_id, doc_sha(ctx), analysis)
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

    return [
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
    ]
