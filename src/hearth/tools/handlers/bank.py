"""Paying bills (sandbox bank only): ask for approval, pay, check a cut-off payment."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hearth.ledger import pence
from hearth.policy.tiers import Tier
from hearth.runtime.events import Actor
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv, account_of, analysis_of
from hearth.tools.inputs import (
    KeyIn,
    PayIn,
    ReasonIn,
)
from hearth.tools.portal import call_json
from hearth.tools.why import bill_why
from hearth.validate.bill import BillAnalysis
from hearth.validate.common import cash

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    svc = env.services
    ledger = env.ledger
    R, C, IRR = Tier.READ, Tier.CONTROL, Tier.IRREVERSIBLE

    async def request_payment_approval(ctx: RunContext, a: ReasonIn) -> dict[str, Any]:
        analysis = analysis_of(ctx, BillAnalysis)
        acct = account_of(analysis)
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
            ctx.run_id, "bank_pay_bill", args, bill_why(analysis), display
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
                    # The first approval's id, kept across retries (agent/payments.py): if
                    # this call is cut off and anything repeats it, the bank does not pay
                    # twice.
                    "key": ctx.artifacts.get("payment_key"),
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

    return [
        ToolSpec(
            "request_payment_approval",
            C,
            "Ask the household to approve paying this bill's"
            " validated total from the bank. Only allowed when the analysis action is pay.",
            ReasonIn,
            request_payment_approval,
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
    ]
