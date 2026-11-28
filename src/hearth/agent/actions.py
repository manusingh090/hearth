"""Running an approved action: the only way an irreversible tool is ever called.

A human approves with `hearth approve <id>` or the dashboard. Code then runs exactly
the approved tool with exactly the approved arguments, through the executor, so the
policy engine checks the token, the payment caps, DLP and the kill switch again.
The sandbox must be reachable first, so an approval is never used up by a dead portal.
In real mode only emails exist, and SMTP must be configured before the approval is used.
"""

from __future__ import annotations

from typing import Any

from hearth.agent.runner import Hearth
from hearth.policy.approvals import ApprovalError
from hearth.runtime.events import Actor
from hearth.runtime.killswitch import Killed
from hearth.runtime.run import RunStatus
from hearth.tools.portal import is_up


async def execute_approval(hearth: Hearth, approval_id: str) -> dict[str, Any]:
    svc = hearth.services
    approval = svc.approvals.get(approval_id)
    if approval.status != "approved":
        raise ApprovalError(f"{approval_id} is {approval.status}; approve it first")
    ctx = svc.start_run(scope=[approval.tool], kind="approved_action")
    ctx.emit(
        "approved_action_started",
        Actor.HUMAN,
        approval_id=approval.id,
        tool=approval.tool,
        display=approval.display,
        decided_by=approval.decided_by,
        original_run=approval.run_id,
    )
    if hearth.real:
        # Real mode can only send email; there is no real portal or bank to drive.
        if approval.tool != "outbox_send" or hearth.mailer is None:
            why = (
                "sending email is not configured (see REAL_LIFE.md)"
                if approval.tool == "outbox_send"
                else f"{approval.tool} only exists in the sandbox"
            )
            ctx.finish(RunStatus.FAILED, f"{why}; the approval was not used")
            return {"ok": False, "run_id": ctx.run_id, "error": why}
    elif not await is_up(hearth.endpoints):
        ctx.finish(RunStatus.FAILED, "the sandbox is not reachable; the approval was not used")
        return {"ok": False, "run_id": ctx.run_id, "error": "sandbox not reachable"}
    try:
        result = await svc.executor.call(ctx, approval.tool, approval.args)
    except Killed as exc:
        ctx.finish(RunStatus.KILLED, f"stopped by the kill switch: {exc}")
        return {"ok": False, "run_id": ctx.run_id, "error": "kill switch engaged"}

    ledger = hearth.ledger
    if result.ok:
        if approval.tool == "portal_confirm_switch":
            for row in ledger.rows("renewals", "quote_id = ?", (approval.args.get("quote_id"),)):
                ledger.update("renewals", row["id"], status="switched")
        elif approval.tool == "bank_pay_bill":
            for row in ledger.rows("bills", "run_id = ? AND status = 'due'", (approval.run_id,)):
                ledger.update("bills", row["id"], status="paid")
        ledger.add_brief_item(ctx.run_id, "done", "info", "Approved action done", approval.display)
        ctx.finish(RunStatus.DONE, f"ran {approval.tool} after human approval")
    else:
        ledger.add_brief_item(
            ctx.run_id,
            "action_needed",
            "warn",
            "Approved action failed",
            f"{approval.display} Error: {result.error}",
        )
        ctx.finish(RunStatus.FAILED, f"{approval.tool} failed: {result.error}")
    ledger.write_brief_markdown(hearth.household.name)
    return {"ok": result.ok, "run_id": ctx.run_id, "result": result.data, "error": result.error}
