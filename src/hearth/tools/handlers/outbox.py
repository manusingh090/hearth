"""Email to a supplier: draft it, ask for approval, send it (checked to the last moment)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hearth.clock import iso
from hearth.ledger import draft_digest
from hearth.policy import dlp
from hearth.policy.tiers import Tier
from hearth.runtime.events import Actor
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv, account_of
from hearth.tools.inputs import (
    DraftIn,
    SendApprovalIn,
    SendIn,
)
from hearth.tools.portal import call_json
from hearth.tools.why import send_why

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    svc = env.services
    ledger = env.ledger
    W, C, IRR = Tier.LOCAL_WRITE, Tier.CONTROL, Tier.IRREVERSIBLE

    async def outbox_draft_email(ctx: RunContext, a: DraftIn) -> dict[str, Any]:
        acct = account_of(ctx.artifacts.get("analysis"))
        found = dlp.scan(
            {"subject": a.subject, "body": a.body},
            ctx.vault,
            ctx.untrusted,
            tokens=ctx.untrusted_tokens,
        )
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

    def _who(ctx: RunContext) -> str:
        acct = getattr(ctx.artifacts.get("analysis"), "account", None)
        return str(getattr(acct, "display", "the supplier"))

    async def request_send_approval(ctx: RunContext, a: SendApprovalIn) -> dict[str, Any]:
        draft = ledger.get("drafts", a.draft_id)
        if draft is None or draft["run_id"] != ctx.run_id:
            raise ToolError("unknown draft: create one with outbox_draft_email in this run")
        args = SendIn(draft_id=a.draft_id, content_sha256=draft_digest(draft)).model_dump(
            mode="json"
        )
        display = f'Send email to {draft["to_addr"]}: "{draft["subject"]}"'
        approval = svc.approvals.request(
            ctx.run_id,
            "outbox_send",
            args,
            send_why(ctx.artifacts.get("analysis"), draft["to_addr"], _who(ctx)),
            display,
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

    async def outbox_send(ctx: RunContext, a: SendIn) -> dict[str, Any]:
        draft = ledger.get("drafts", a.draft_id)
        if draft is None or draft["status"] != "draft":
            raise ToolError("draft not found or already sent")
        if draft_digest(draft) != a.content_sha256:
            raise ToolError(
                "the email is not the one that was approved (its recipient, subject or body"
                " changed): nothing sent, ask again"
            )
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

    return [
        ToolSpec(
            "outbox_draft_email",
            W,
            "Write a draft email to this account's registered"
            " contact. It is only a draft; sending needs a human approval.",
            DraftIn,
            outbox_draft_email,
        ),
        ToolSpec(
            "request_send_approval",
            C,
            "Ask the household to approve sending a draft email.",
            SendApprovalIn,
            request_send_approval,
        ),
        ToolSpec(
            "outbox_send",
            IRR,
            "Send a drafted email (irreversible).",
            SendIn,
            outbox_send,
            timeout_s=40,
        ),
    ]
