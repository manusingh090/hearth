"""The tools every run has: the brief, reminders, and finishing the run."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from hearth.policy.tiers import Tier
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv
from hearth.tools.inputs import (
    BriefIn,
    FinishIn,
    ReminderIn,
)
from hearth.validate.common import parse_date

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    ledger = env.ledger
    W, C = Tier.LOCAL_WRITE, Tier.CONTROL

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
    ]
