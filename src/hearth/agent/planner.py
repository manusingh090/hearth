"""The planner: the model decides, the executor acts, every step is audited.

Two modes, same tools, same policy engine:
- loop: the classic tool-use loop, one or more tool calls per model turn.
- batch: plan-then-execute. The model returns the whole plan as JSON in one call;
  code runs the steps in order (later steps can use earlier results through
  {{id.field}} references); if a step fails, the model sees the results so far and
  revises the plan, at most twice. Far fewer model calls, which keeps free-tier
  token limits workable and makes runs more predictable.

The model only ever sees the case file (typed facts, code's analysis, flag codes
without the hidden text) and tool results. Every tool call goes through the
executor, so the policy engine and the kill switch apply to each one.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from hearth.agent.prompts import NUDGE, planner_system
from hearth.llm import LLMRequest, LLMResult, ToolDef, parse_json_text, tool_results, user
from hearth.llm.schema import simple_schema
from hearth.runtime.events import Actor
from hearth.runtime.executor import Executor
from hearth.runtime.run import RunContext
from hearth.tools.base import ToolSpec

MAX_TURNS = 10
MAX_REVISIONS = 2
MAX_STEPS = 12
MAX_RESULT_CHARS = 4000

Complete = Callable[[str, LLMRequest], Awaitable[LLMResult]]


@dataclass
class PlannerOutcome:
    outcome: str
    summary: str
    turns: int
    tool_calls: int


def compact(value: Any) -> Any:
    """Drop empty values so the case file costs fewer tokens."""
    if isinstance(value, dict):
        out = {k: compact(v) for k, v in value.items()}
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [compact(v) for v in value]
    return value


def case_text(case: dict[str, Any]) -> str:
    return "Case file (JSON, built by Hearth's code):\n" + json.dumps(
        compact(case), ensure_ascii=False, separators=(",", ":")
    )


# --- loop mode ----------------------------------------------------------------------------


async def run_planner(
    ctx: RunContext,
    executor: Executor,
    complete: Complete,
    model: str,
    effort: str,
    case: dict[str, Any],
    scope: list[str],
    doc_type: str = "other",
) -> PlannerOutcome:
    tools = [ToolDef(s.name, s.description, s.input_model) for s in executor.specs(scope)]
    system = planner_system(doc_type, "loop")
    messages: list[dict[str, Any]] = [user(case_text(case))]
    nudged = False
    calls = 0
    turn = 0
    for turn in range(1, MAX_TURNS + 1):
        req = LLMRequest(
            model=model,
            system=system,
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
            else:
                content = await _call(ctx, executor, scope, call.name, call.arguments)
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
        return PlannerOutcome("needs_human", f"no finish_run after {MAX_TURNS} turns", turn, calls)
    return PlannerOutcome(finish["outcome"], finish["summary"], turn, calls)


async def _call(
    ctx: RunContext, executor: Executor, scope: list[str], name: str, args: dict[str, Any]
) -> dict[str, Any]:
    if name not in scope:
        ctx.emit("tool_call_rejected", Actor.POLICY, tool=name, code="out_of_scope")
        return {
            "ok": False,
            "error": f"{name} is not available in this run",
            "code": "denied:out_of_scope",
        }
    return (await executor.call(ctx, name, args)).for_model()


# --- batch mode ---------------------------------------------------------------------------


class Step(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str | None = None
    tool: str
    args: dict[str, Any] = {}


class BatchPlan(BaseModel):
    model_config = ConfigDict(extra="ignore")
    steps: list[Step]
    outcome: Literal["done", "awaiting_approval", "needs_human"] = "needs_human"
    summary: str = ""


_REF = re.compile(r"\{\{\s*([A-Za-z0-9_\-]+)\.([A-Za-z0-9_.\-]+)\s*\}\}")


class UnresolvedReference(Exception):
    pass


def _lookup(outputs: dict[str, Any], step_id: str, path: str) -> Any:
    if step_id not in outputs:
        raise UnresolvedReference(f"no earlier step called {step_id!r} succeeded")
    value: Any = outputs[step_id]
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            raise UnresolvedReference(f"{step_id} has no field {path!r}")
        value = value[part]
    return value


def substitute(value: Any, outputs: dict[str, Any]) -> Any:
    """Fill {{id.field}} references with results of earlier steps."""
    if isinstance(value, dict):
        return {k: substitute(v, outputs) for k, v in value.items()}
    if isinstance(value, list):
        return [substitute(v, outputs) for v in value]
    if isinstance(value, str):
        whole = _REF.fullmatch(value.strip())
        if whole:
            return _lookup(outputs, whole.group(1), whole.group(2))
        return _REF.sub(lambda m: str(_lookup(outputs, m.group(1), m.group(2))), value)
    return value


def describe_tools(specs: list[ToolSpec]) -> str:
    lines = []
    for spec in specs:
        props = simple_schema(spec.input_model).get("properties", {})
        args = []
        for name, sub in props.items():
            kind = "|".join(sub["enum"]) if "enum" in sub else sub.get("type", "any")
            args.append(f"{name}: {kind}")
        lines.append(f"- {spec.name}({', '.join(args)}): {spec.description}")
    return "\n".join(lines)


async def run_batch_planner(
    ctx: RunContext,
    executor: Executor,
    complete: Complete,
    model: str,
    effort: str,
    case: dict[str, Any],
    scope: list[str],
    doc_type: str = "other",
) -> PlannerOutcome:
    system = planner_system(doc_type, "batch")
    prompt = (
        case_text(case)
        + "\n\nTools you can use:\n"
        + describe_tools(executor.specs(scope))
        + "\n\nReply with the JSON plan only."
    )
    messages: list[dict[str, Any]] = [user(prompt)]
    outputs: dict[str, Any] = {}
    log: list[dict[str, Any]] = []
    calls = 0
    plan: BatchPlan | None = None
    attempt = 0

    for attempt in range(MAX_REVISIONS + 1):
        result = await complete(
            "plan_batch",
            LLMRequest(
                model=model,
                system=system,
                messages=messages,
                json_object=True,
                max_tokens=3000,
                effort=effort,
            ),
        )
        if result.stop == "refusal":
            return PlannerOutcome(
                "needs_human", "the model declined to plan this case", attempt + 1, calls
            )
        try:
            plan = BatchPlan.model_validate(parse_json_text(result.text))
        except (ValueError, ValidationError) as exc:
            ctx.emit(
                "planner_note",
                Actor.PLANNER,
                turn=attempt + 1,
                text=f"plan was not valid JSON for the plan format: {str(exc)[:300]}",
            )
            messages += [
                result.assistant_message(),
                user(
                    "That was not a valid plan. Reply with the JSON object only, in"
                    " the format described."
                ),
            ]
            continue
        steps = plan.steps[:MAX_STEPS]
        ctx.emit(
            "planner_plan",
            Actor.PLANNER,
            revision=attempt,
            outcome=plan.outcome,
            summary=plan.summary[:600],
            steps=[{"id": s.id, "tool": s.tool, "args": s.args} for s in steps],
        )

        failed: dict[str, Any] | None = None
        for index, step in enumerate(steps, start=1):
            calls += 1
            try:
                args = substitute(step.args, outputs)
            except UnresolvedReference as exc:
                content = {"ok": False, "error": str(exc), "code": "bad_reference"}
            else:
                ctx.emit(
                    "planner_decision",
                    Actor.PLANNER,
                    turn=attempt + 1,
                    step=index,
                    tool=step.tool,
                    arguments=args,
                )
                content = await _call(ctx, executor, scope, step.tool, args)
            entry = {"step": index, "id": step.id, "tool": step.tool, **content}
            log.append(entry)
            if content.get("ok") and step.id:
                outputs[step.id] = content.get("result")
            if not content.get("ok"):
                failed = entry
                break
        if failed is None:
            break
        messages += [
            result.assistant_message(),
            user(
                "Results so far, in order (steps that succeeded have already happened; do not"
                " repeat them unless the failure means you must):\n"
                + json.dumps(log, ensure_ascii=False, default=str)[:MAX_RESULT_CHARS]
                + f"\n\nStep {failed['step']} ({failed['tool']}) failed: {failed.get('error')}."
                " Reply with a revised JSON plan for what is left. If it cannot be done, record"
                " what happened, tell the household with brief_add, and finish with needs_human."
            ),
        ]
    else:
        if "finish" not in ctx.artifacts:
            return PlannerOutcome(
                "needs_human",
                f"the plan could not be completed after {MAX_REVISIONS} revisions",
                attempt + 1,
                calls,
            )

    if "finish" not in ctx.artifacts and plan is not None and "finish_run" in scope:
        calls += 1
        await _call(
            ctx,
            executor,
            scope,
            "finish_run",
            {"outcome": plan.outcome, "summary": plan.summary[:600] or "plan completed"},
        )
    finish = ctx.artifacts.get("finish")
    if not finish:
        return PlannerOutcome(
            "needs_human", "the planner never produced a usable plan", attempt + 1, calls
        )
    return PlannerOutcome(finish["outcome"], finish["summary"], attempt + 1, calls)
