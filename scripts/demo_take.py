"""The take that makes traces/: DEMO.md's script, with the clicks a person makes in the
video done here by code instead.

Every one of those clicks (Kill, Resume, approve, make the rule, answer the question) is
made by this script and labelled `script:demo-take`: a stand-in for a person, never
credited as one. The trail's actor fields credit them to code, so no event in a take made
this way has a human actor.

From a fresh clone, at the commit you want evidence for:

    uv sync
    # live, on Groq (needs GROQ_API_KEY in .env):
    HEARTH_FAULTS=portal_slow uv run python scripts/demo_take.py
    # or with no key, playing back the recorded model answers:
    HEARTH_LLM_MODE=replay HEARTH_FAULTS=portal_slow uv run python scripts/demo_take.py

`portal_slow` makes each sandbox portal call take 5 seconds, so the kill lands on a call in
flight. Replay mode plays the recorded model answers (tests/cassettes) and is labelled
"replay" in every trace. The runs land in traces/, the kill and resume in
private/state/control.jsonl, and what happened in out/demo-take-summary.json.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from hearth.agent.actions import execute_approval
from hearth.agent.followup import pay_now_under_rule
from hearth.app import follow_up, inbox_files, open_runtime, process_all, stage_demo
from hearth.config import load_settings

BY = "script:demo-take"  # who clicked: this script, standing in for a person
summary: list[dict[str, Any]] = []


def show(label: str, runs: list[Any]) -> None:
    print(f"--- {label}")
    for r in runs:
        print(f"  {r.run_id} | {r.file} | {r.status} | {r.reason}")
        summary.append({"step": label, "run": r.run_id, "file": r.file, "status": r.status})


async def main() -> None:
    home = Path.cwd()
    rt = await open_runtime(load_settings(home))
    svc = rt.services
    loop = asyncio.get_running_loop()
    in_flight = asyncio.Event()

    def watch(event: Any) -> None:
        if event.type == "tool_call_started" and str(event.data.get("tool", "")).startswith(
            "portal"
        ):
            loop.call_soon_threadsafe(in_flight.set)

    unsubscribe = svc.bus.subscribe(watch)
    try:
        # 0:00 Run demo; the kill is pulled while a supplier-portal call is in flight
        batch = asyncio.create_task(process_all(rt, stage_demo(rt.settings)))
        await asyncio.wait_for(in_flight.wait(), 180)
        info = svc.stop("pressed while a portal call was in flight", by=BY)
        show("run demo (stopped mid-call)", await batch)
        await asyncio.sleep(0.5)
        print("--- stopped in ms:", (svc.kill.last or {}).get("stopped_in_ms"), info.get("reason"))
        svc.resume("checked, carry on", by=BY)
        unsubscribe()
        # What the dashboard's inbox watcher does after a resume: whatever isn't handled
        handled = {r[0] for r in svc.conn.execute("SELECT path FROM documents")}
        rest = [p for p in inbox_files(rt.settings.inbox_dir) if p.as_posix() not in handled]
        show("picked up again after resume", await process_all(rt, rest))
        show("follow-ups after the batch", await follow_up(rt))
        # Approve the Kestrel switch
        pending = svc.approvals.list("pending")
        kestrel = next(
            a for a in pending if a.tool == "portal_confirm_switch" and "Kestrel" in a.display
        )
        svc.approvals.approve(kestrel.id, by=BY)
        r = await execute_approval(rt.hearth, kestrel.id)
        print("--- approve Kestrel:", r["ok"], r["run_id"])
        summary.append(
            {
                "step": "approve Kestrel",
                "run": r["run_id"],
                "file": "approved action",
                "status": "done" if r["ok"] else "failed",
            }
        )
        # A standing rule for the Larkfield bill, as the dashboard suggests it
        pay = next(a for a in svc.approvals.list("pending") if a.tool == "bank_pay_bill")
        amount = Decimal(str(pay.args["amount"]))
        most = (amount * Decimal("1.5") / 5).to_integral_value(ROUND_CEILING) * 5
        rt.hearth.rules.create("bank_pay_bill", pay.args["payee"], most, by=BY, basis=amount)
        show("pay under the rule", await pay_now_under_rule(rt.hearth, pay.id))
        # The renewal letter that asks a question, and the answer
        letter = home / "fixtures" / "demo-extra" / "larkfield-renewal-letter.eml"
        show("renewal letter", [await rt.hearth.process(letter)])
        q = rt.hearth.questions.pending()[0]
        show("answer", [await rt.hearth.answer(q["id"], "Unlimited Flex", BY)])
        show("follow up as of 2027-01-03", await follow_up(rt, date(2027, 1, 3)))
    finally:
        rt.close()
    out = rt.settings.out_dir / "demo-take-summary.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(summary, indent=1), encoding="utf-8")
    print("summary:", out)


if __name__ == "__main__":
    asyncio.run(main())
