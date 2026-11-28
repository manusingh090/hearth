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
    by_rule = (approval.decided_by or "").startswith("rule:") or (
        approval.decided_by == "undo-window"
    )
    ctx.emit(
        "approved_action_started",
        Actor.POLICY if by_rule else Actor.HUMAN,  # a standing rule, not a person, said yes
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
    ctx.artifacts["approval_id"] = approval.id  # the bank's idempotency key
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
        if approval.tool == "bank_pay_bill" and not by_rule:
            _offer_rule(hearth, ctx.run_id, str(approval.args.get("payee")))
        ctx.finish(
            RunStatus.DONE,
            f"ran {approval.tool} under {approval.decided_by}"
            if by_rule
            else f"ran {approval.tool} after human approval",
        )
    else:
        # The approval stays used: if the action half-happened (a payment that went through
        # before a timeout), retrying it automatically could do it twice. Instead the
        # household gets a fresh request for the identical action and decides.
        retry = None
        if not svc.kill.engaged():
            caution = (
                " Check your bank first: the first attempt may have gone through."
                if approval.tool == "bank_pay_bill"
                else ""
            )
            retry = svc.approvals.request(
                ctx.run_id,
                approval.tool,
                approval.args,
                f"the approved attempt failed ({str(result.error)[:120]}); approve again to"
                f" retry.{caution}",
                approval.display,
            )
            ctx.emit(
                "approval_requested",
                Actor.POLICY,
                approval_id=retry.id,
                tool=approval.tool,
                display=approval.display,
                replaces=approval.id,
            )
        ledger.add_brief_item(
            ctx.run_id,
            "action_needed",
            "warn",
            "Approved action failed",
            f"{approval.display} Error: {result.error}."
            + (" Approve it again to retry." if retry else ""),
        )
        ctx.finish(RunStatus.FAILED, f"{approval.tool} failed: {result.error}")
    ledger.write_brief_markdown(hearth.household.name)
    return {"ok": result.ok, "run_id": ctx.run_id, "result": result.data, "error": result.error}


def _offer_rule(hearth: Hearth, run_id: str, payee: str) -> None:
    """After a person approves the same payee's bill, unchanged, a second time: offer a
    standing rule once in the brief (the dashboard shows it with a button)."""
    from hearth.agent.autopilot import rule_suggestions

    key = f"rule_suggested:{payee}"
    if key in hearth.ledger.follow_up_keys():
        return
    for s in rule_suggestions(hearth):
        if s["payee"] == payee:
            hearth.ledger.add_brief_item(
                run_id,
                "watch",
                "info",
                f"Let Hearth pay {s['display']} by itself?",
                f"You approved {s['display']}'s bill {s['times']} times as it was"
                f" ({', '.join(s['amounts'])}). A standing rule would let Hearth pay it when"
                f" it is close to that, up to {s['max']}. Make one on the Approvals page, or"
                " ignore this.",
            )
            hearth.ledger.record_follow_up(key, "rule_suggested", run_id)
