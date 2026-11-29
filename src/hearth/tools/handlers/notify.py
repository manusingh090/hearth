"""Telling the household (real and trial mode): run notifications and the weekly digest."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from hearth.policy import dlp
from hearth.policy.tiers import Tier
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv
from hearth.tools.inputs import (
    NoArgs,
)

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    svc = env.services
    ledger = env.ledger
    X = Tier.EXTERNAL_REVERSIBLE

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
        found = dlp.scan(
            {"subject": subject, "body": body},
            ctx.vault,
            ctx.untrusted,
            tokens=ctx.untrusted_tokens,
        )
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
        found = dlp.scan(
            {"subject": subject, "body": body},
            ctx.vault,
            ctx.untrusted,
            tokens=ctx.untrusted_tokens,
        )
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

    return [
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
