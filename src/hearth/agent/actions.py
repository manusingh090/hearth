"""Running an approved action: the only way an irreversible tool is ever called.

A human approves with `hearth approve <id>` or the dashboard. Code then runs exactly
the approved tool with exactly the approved arguments, through the executor, so the
policy engine checks the token, the payment caps, DLP and the kill switch again.
The sandbox must be reachable first, so an approval is never used up by a dead portal.
In real mode only emails exist, and SMTP must be configured before the approval is used.
"""

from __future__ import annotations

from typing import Any

from hearth.agent.payments import bank_has, carry_key, open_bill, payment_key, settle
from hearth.agent.runner import Hearth
from hearth.clock import utcnow
from hearth.policy.approvals import ApprovalError
from hearth.runtime.events import Actor, actor_for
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
        actor_for(approval.decided_by),  # a person, a standing rule, or a script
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
    key = payment_key(svc.conn, approval)  # the bank's idempotency key, kept across retries
    ctx.artifacts["payment_key"] = key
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
            # Found by what was paid, not by run: a retry approved later settles it too.
            bill = open_bill(ledger, approval.args)
            if bill is not None:
                ledger.update("bills", bill["id"], status="paid")
        ledger.add_brief_item(ctx.run_id, "done", "info", "Approved action done", approval.display)
        if approval.tool == "bank_pay_bill" and not by_rule:
            _offer_rule(hearth, ctx.run_id, str(approval.args.get("payee")))
        # Say who decided as the trail credits them: only "human:..." is a person.
        approver = (
            "a person's approval"
            if actor_for(approval.decided_by) == Actor.HUMAN
            else f"approval by {approval.decided_by or 'unknown'}"
        )
        ctx.finish(
            RunStatus.DONE,
            f"ran {approval.tool} under {approval.decided_by}"
            if by_rule
            else f"ran {approval.tool} after {approver}",
        )
    else:
        # The approval stays used: if the action half-happened (a payment that went through
        # before a timeout), retrying it automatically could do it twice. A payment is first
        # looked up at the bank by its key; only if the bank did not take it does the
        # household get a fresh request, which keeps the same key.
        retry = None
        bank_said: dict[str, Any] | None = None
        if approval.tool == "bank_pay_bill" and not svc.kill.engaged():
            bank_said = await bank_has(hearth, ctx, key)
            if bank_said:
                settle(hearth, ctx.run_id, approval.tool, approval.args, utcnow())
                ctx.emit("payment_confirmed_by_bank", Actor.CODE, key=key, payment=bank_said)
                ledger.add_brief_item(
                    ctx.run_id,
                    "done",
                    "info",
                    "Paid (the bank confirmed it)",
                    f"{approval.display} The call failed ({str(result.error)[:80]}), but the"
                    " bank shows the payment was made, so the bill is marked paid and"
                    " nothing is retried.",
                )
                ctx.finish(RunStatus.DONE, "paid: the bank confirmed it after the call failed")
                ledger.write_brief_markdown(hearth.household.name)
                return {"ok": True, "run_id": ctx.run_id, "result": bank_said, "error": None}
        if not svc.kill.engaged():
            caution = ""
            if approval.tool == "bank_pay_bill":
                caution = (
                    " The bank confirms the first attempt was not paid."
                    if bank_said == {}
                    else " Hearth could not check with the bank, but a retry carries the same"
                    " payment key, so the bank will not pay twice."
                )
            retry = svc.approvals.request(
                ctx.run_id,
                approval.tool,
                approval.args,
                f"the approved attempt failed ({str(result.error)[:120]}); approve again to"
                f" retry.{caution}",
                approval.display,
            )
            if approval.tool == "bank_pay_bill":
                carry_key(svc.conn, retry.id, key)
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
