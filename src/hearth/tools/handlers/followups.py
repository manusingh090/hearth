"""Follow-up steps, run by code only (agent/followup.py), never offered to the model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hearth.policy.tiers import Tier
from hearth.runtime.events import Actor
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv
from hearth.tools.inputs import (
    ApprovalIdIn,
    BillIdIn,
    ClaimIdIn,
)
from hearth.validate.common import add_working_days

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    svc = env.services
    ledger = env.ledger
    W, C = Tier.LOCAL_WRITE, Tier.CONTROL

    async def ledger_mark_bill_paid(ctx: RunContext, a: BillIdIn) -> dict[str, Any]:
        """Only when the bank shows the payment; also withdraws any approval to pay it."""
        from hearth.agent.followup import bank_payment

        bill = ledger.get("bills", a.bill_id)
        if bill is None or bill["status"] != "due":
            raise ToolError("no open bill with that id")
        paid = bank_payment(env.hearth, bill) if env.hearth else None
        if paid is None:
            raise ToolError("no matching payment in the imported bank exports")
        if not ledger.use_payment(paid, a.bill_id):  # one bank debit pays one bill
            raise ToolError(f"bank payment {paid['txn_id']} already paid another bill")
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
        from hearth.agent.followup import REASKED, REASKED_AFTER_KILL

        old = svc.approvals.get(a.approval_id)
        voided = old.status == "void" and (old.decided_by or "").startswith("kill switch")
        if old.status != "pending" and not voided:
            raise ToolError(f"{a.approval_id} is {old.status}")
        if not voided:
            svc.approvals.lapse(old.id)
        why = REASKED_AFTER_KILL if voided else REASKED
        new = svc.approvals.request(ctx.run_id, old.tool, old.args, why, old.display)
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

    return [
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
    ]
