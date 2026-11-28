"""The tool executor: the only path from a model's tool call to a real action.

For every call: validate arguments against the tool's strict model, ask the
policy engine, run the handler under the kill switch with a timeout, retry only
tools declared safe to retry, and record each step in the audit trail.
Failures come back as results the model can read; only the kill switch raises.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

import httpx
from pydantic import ValidationError

from hearth.clock import new_id
from hearth.jsonutil import to_jsonable
from hearth.policy.egress import EgressBlocked
from hearth.policy.engine import Code, PolicyEngine
from hearth.runtime.events import Actor
from hearth.runtime.killswitch import Killed
from hearth.runtime.run import RunContext
from hearth.tools.base import ToolError, ToolResult, ToolSpec


class Executor:
    def __init__(self, tools: Iterable[ToolSpec], policy: PolicyEngine, backoff_s: float = 0.5):
        self._tools: dict[str, ToolSpec] = {}
        for spec in tools:
            if spec.name in self._tools:
                raise ValueError(f"duplicate tool {spec.name}")
            self._tools[spec.name] = spec
        self.policy = policy
        self.backoff_s = backoff_s
        self.tripwires: Any = None  # runtime/tripwires.py, set by Services

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def specs(self, scope: Iterable[str]) -> list[ToolSpec]:
        return [self._tools[n] for n in sorted(set(scope)) if n in self._tools]

    async def call(self, ctx: RunContext, name: str, raw_args: dict[str, Any]) -> ToolResult:
        call_id = new_id("call")
        spec = self._tools.get(name)
        if spec is None:
            ctx.emit("tool_call_rejected", Actor.POLICY, call_id=call_id, tool=name, code="unknown")
            return ToolResult(
                False, error=f"unknown tool {name}", code="unknown_tool", call_id=call_id
            )

        try:
            args_model = spec.input_model.model_validate(raw_args)
        except ValidationError as exc:
            problems = [
                {"loc": ".".join(map(str, e["loc"])), "msg": e["msg"]}
                for e in exc.errors(include_input=False, include_url=False)
            ]
            ctx.emit(
                "tool_call_rejected",
                Actor.POLICY,
                call_id=call_id,
                tool=name,
                code="invalid_args",
                problems=problems,
            )
            return ToolResult(
                False, error=f"invalid arguments: {problems}", code="invalid_args", call_id=call_id
            )
        args = args_model.model_dump(mode="json")
        if self.tripwires is not None:
            self.tripwires.count_call(ctx, name, args)

        decision = self.policy.authorize(ctx, spec, args)
        ctx.emit(
            "policy_decision",
            Actor.POLICY,
            call_id=call_id,
            tool=name,
            tier=spec.tier,
            allowed=decision.allowed,
            code=decision.code,
            reason=decision.reason,
            approval_id=decision.approval_id,
            findings=[{"kind": f.kind, "field": f.field} for f in decision.findings],
        )
        if not decision.allowed:
            if decision.code is Code.KILLED:
                raise Killed(decision.reason)
            if decision.code is Code.DLP and self.tripwires is not None:
                kinds = sorted({f.kind for f in decision.findings}) or ["blocked data"]
                self.tripwires.blocked_outbound(ctx, f"{', '.join(kinds)} via {name}")
            return ToolResult(
                False, error=decision.reason, code=f"denied:{decision.code}", call_id=call_id
            )

        ctx.emit("tool_call_started", call_id=call_id, tool=name, tier=spec.tier, args=args)
        attempts = 1 + spec.retries
        error, code = "unknown error", "failed"
        for attempt in range(1, attempts + 1):
            try:
                coro = asyncio.wait_for(spec.handler(ctx, args_model), spec.timeout_s)
                data = to_jsonable(await ctx.kill.run_guarded(coro))
            except Killed:
                ctx.emit(
                    "tool_call_cancelled",
                    call_id=call_id,
                    tool=name,
                    attempt=attempt,
                    reason="kill switch: cancelled before it finished",
                    ms_after_kill=ctx.kill.ms_since_trip(),
                )
                raise
            except EgressBlocked as exc:
                ctx.emit(
                    "tool_call_failed",
                    call_id=call_id,
                    tool=name,
                    attempt=attempt,
                    code="egress_blocked",
                    error=exc.reason,
                    will_retry=False,
                )
                if self.tripwires is not None:
                    self.tripwires.blocked_egress(ctx, f"{name} tried to reach a host off the list")
                return ToolResult(False, error=str(exc), code="egress_blocked", call_id=call_id)
            except TimeoutError:
                error, code, retryable = f"timed out after {spec.timeout_s:.0f}s", "timeout", True
            except ToolError as exc:
                error, code, retryable = str(exc), "tool_error", exc.retryable
            except httpx.TransportError as exc:
                error, code, retryable = f"network error: {type(exc).__name__}", "network", True
            except Exception as exc:
                error, code, retryable = f"{type(exc).__name__}: {exc}", "error", False
            else:
                self.policy.after_success(ctx, spec, args)
                ctx.emit(
                    "tool_call_finished", call_id=call_id, tool=name, attempt=attempt, result=data
                )
                return ToolResult(True, data=data, call_id=call_id)

            will_retry = retryable and attempt < attempts
            ctx.emit(
                "tool_call_failed",
                call_id=call_id,
                tool=name,
                attempt=attempt,
                code=code,
                error=error,
                will_retry=will_retry,
            )
            if not will_retry:
                break
            await ctx.kill.run_guarded(asyncio.sleep(self.backoff_s * attempt))

        return ToolResult(False, error=error, code=code, call_id=call_id)
