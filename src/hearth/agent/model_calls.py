"""Every model call a run makes: guarded by the kill switch, metered, logged, and
switched to the backup model when the first one is down."""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from hearth.config import fallback_models
from hearth.llm import LLMRequest, LLMResult, LLMUnavailable, Session
from hearth.runtime.cost import PriceTable
from hearth.runtime.events import Actor
from hearth.runtime.run import RunContext
from hearth.runtime.services import Services

log = logging.getLogger(__name__)


class ModelCalls:
    """Part of Hearth (agent/runner.py)."""

    if TYPE_CHECKING:
        services: Services
        settings: Any
        prices: PriceTable

    # --- model calls, guarded and metered -----------------------------------------------

    def _completer(
        self, ctx: RunContext, session: Session
    ) -> Callable[[str, LLMRequest], Awaitable[LLMResult]]:
        async def complete(purpose: str, req: LLMRequest) -> LLMResult:
            ctx.kill.check()
            ctx.budget.check_time()
            started = time.monotonic()
            ctx.emit(
                "llm_call_started",
                Actor.CODE,
                purpose=purpose,
                model=req.model,
                mode=session.mode,
                messages=len(req.messages),
                tools=len(req.tools),
            )
            try:
                result = await ctx.kill.run_guarded(session.complete(purpose, req))
            except LLMUnavailable as exc:
                # The model is down (rate limit, quota, outage): try the backup model once,
                # and say so in the trace. Replays have no backup recordings. A kill
                # pulled meanwhile wins: no backup model, no retry.
                ctx.kill.check()
                backups = (
                    [] if session.mode == "replay" else fallback_models(self.settings, req.model)
                )
                if not backups:
                    raise
                ctx.emit(
                    "llm_fallback",
                    Actor.CODE,
                    purpose=purpose,
                    model=req.model,
                    fallback=backups[0],
                    error=str(exc)[:300],
                )
                req = replace(req, model=backups[0])
                result = await ctx.kill.run_guarded(session.complete(purpose, req))
            tokens = result.usage.get("input_tokens", 0) + result.usage.get("output_tokens", 0)
            cost = self.prices.cost_usd(result.model or req.model, result.usage)
            ctx.artifacts["cost_usd"] = ctx.artifacts.get("cost_usd", 0.0) + cost
            ctx.emit(
                "llm_call_finished",
                Actor.CODE,
                purpose=purpose,
                model=result.model,
                mode=session.mode,
                stop=result.stop,
                usage=result.usage,
                cost_usd=cost,
                cost_total_usd=round(ctx.artifacts["cost_usd"], 6),
                tool_calls=[c.name for c in result.tool_calls],
                seconds=round(time.monotonic() - started, 2),
            )
            ctx.budget.charge_llm(tokens)
            if self.services.tripwires is not None:
                self.services.tripwires.add_tokens(ctx, tokens)
            return result

        return complete
