"""The planner loop: the model decides, the executor acts, every step is audited.

The model only ever sees the case file (typed facts, code's analysis, flags without
the hidden text) and tool results. Each tool call goes through the executor, so the
policy engine and the kill switch apply to every one.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from hearth.agent.prompts import NUDGE, PLANNER_SYSTEM
from hearth.llm import LLMRequest, LLMResult, ToolDef, tool_results, user
from hearth.runtime.events import Actor
from hearth.runtime.executor import Executor
from hearth.runtime.run import RunContext

MAX_TURNS = 10
MAX_RESULT_CHARS = 4000

Complete = Callable[[str, LLMRequest], Awaitable[LLMResult]]


@dataclass
class PlannerOutcome:
    outcome: str
    summary: str
    turns: int
    tool_calls: int


async def run_planner(
    ctx: RunContext,
    executor: Executor,
    complete: Complete,
    model: str,
    effort: str,
    case: dict[str, Any],
    scope: list[str],
) -> PlannerOutcome:
    tools = [ToolDef(s.name, s.description, s.input_model) for s in executor.specs(scope)]
    messages: list[dict[str, Any]] = [
        user(
            "Case file (JSON, built by Hearth's code):\n"
            + json.dumps(case, indent=1, ensure_ascii=False)
        )
    ]
    nudged = False
    calls = 0
    for turn in range(1, MAX_TURNS + 1):
        req = LLMRequest(
            model=model,
            system=PLANNER_SYSTEM,
            messages=messages,
            tools=tools,
            max_tokens=4000,
            effort=effort,
        )
        result = await complete("plan", req)
        if result.text.strip():
            ctx.emit("planner_note", Actor.PLANNER, turn=turn, text=result.text.strip()[:1500])
        if result.stop == "refusal":
            return PlannerOutcome(
                "needs_human", "the model declined to plan this case", turn, calls
            )
        if not result.tool_calls:
            if "finish" in ctx.artifacts:
                break
            if nudged:
                return PlannerOutcome(
                    "needs_human", "the planner stopped without finishing", turn, calls
                )
            nudged = True
            messages += [result.assistant_message(), user(NUDGE)]
            continue

        messages.append(result.assistant_message())
        results = []
        for call in result.tool_calls:
            calls += 1
            ctx.emit(
                "planner_decision",
                Actor.PLANNER,
                turn=turn,
                tool=call.name,
                arguments=call.arguments,
            )
            if call.error:
                content = {"ok": False, "error": call.error, "code": "bad_arguments"}
            elif call.name not in scope:
                content = {
                    "ok": False,
                    "error": f"{call.name} is not available in this run",
                    "code": "denied:out_of_scope",
                }
                ctx.emit("tool_call_rejected", Actor.POLICY, tool=call.name, code="out_of_scope")
            else:
                content = (await executor.call(ctx, call.name, call.arguments)).for_model()
            text = json.dumps(content, ensure_ascii=False, default=str)[:MAX_RESULT_CHARS]
            results.append(
                {
                    "id": call.id,
                    "name": call.name,
                    "content": text,
                    "is_error": not content.get("ok", False),
                }
            )
        messages.append(tool_results(results))
        if "finish" in ctx.artifacts:
            break
    finish = ctx.artifacts.get("finish")
    if not finish:
        return PlannerOutcome(
            "needs_human", f"no finish_run after {MAX_TURNS} turns", MAX_TURNS, calls
        )
    return PlannerOutcome(finish["outcome"], finish["summary"], turn, calls)
