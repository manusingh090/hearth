"""Supplier portals (sandbox only): read the account, prepare and confirm a switch."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from hearth.policy.tiers import Tier
from hearth.runtime.events import Actor
from hearth.tools.base import ToolError, ToolSpec
from hearth.tools.env import ToolEnv, account_of, analysis_of
from hearth.tools.inputs import (
    ConfirmSwitchIn,
    NoArgs,
    PrepareIn,
    QuoteIn,
    SwitchApprovalIn,
)
from hearth.tools.portal import call_json
from hearth.tools.why import switch_why
from hearth.validate.common import cash
from hearth.validate.renewal import RenewalAnalysis

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext


def specs(env: ToolEnv) -> list[ToolSpec]:
    svc = env.services
    R, X, C, IRR = Tier.READ, Tier.EXTERNAL_REVERSIBLE, Tier.CONTROL, Tier.IRREVERSIBLE

    def portal_base(key: str) -> str:
        base = env.endpoints.portals.get(key)
        if not base:
            raise ToolError(f"no registered portal for {key}")
        return base

    async def portal_get_account(ctx: RunContext, a: NoArgs) -> dict[str, Any]:
        acct = account_of(analysis_of(ctx, RenewalAnalysis))
        async with svc.http_client(ctx) as client:
            return await call_json(
                client, "GET", f"{portal_base(acct.key)}/accounts/{acct.account}"
            )

    async def portal_prepare_switch(ctx: RunContext, a: PrepareIn) -> dict[str, Any]:
        analysis = analysis_of(ctx, RenewalAnalysis)
        acct = account_of(analysis)
        plan = next(
            (p for p in analysis.plans if p.name.casefold() == a.plan_name.strip().casefold()), None
        )
        if plan is None:
            raise ToolError(
                f"no plan named {a.plan_name!r}; the offer lists {[p.name for p in analysis.plans]}"
            )
        if not plan.eligible:
            raise ToolError(
                f"{plan.name} is not eligible: {'; '.join(plan.unmet) or 'cannot be costed'}"
            )
        if plan.is_current:
            raise ToolError(f"{plan.name} is already the current plan")
        async with svc.http_client(ctx) as client:
            quote = await call_json(
                client,
                "POST",
                f"{portal_base(acct.key)}/quotes",
                json={"account": acct.account, "plan": plan.name},
            )
        ctx.artifacts.setdefault("quotes", {})[quote["quote_id"]] = quote
        return quote

    async def portal_get_quote(ctx: RunContext, a: QuoteIn) -> dict[str, Any]:
        acct = account_of(analysis_of(ctx, RenewalAnalysis))
        async with svc.http_client(ctx) as client:
            quote = await call_json(client, "GET", f"{portal_base(acct.key)}/quotes/{a.quote_id}")
        ctx.artifacts.setdefault("quotes", {})[a.quote_id] = quote
        return quote

    async def portal_cancel_quote(ctx: RunContext, a: QuoteIn) -> dict[str, Any]:
        acct = account_of(analysis_of(ctx, RenewalAnalysis))
        async with svc.http_client(ctx) as client:
            quote = await call_json(
                client, "DELETE", f"{portal_base(acct.key)}/quotes/{a.quote_id}"
            )
        ctx.artifacts.setdefault("quotes", {})[a.quote_id] = quote
        return quote

    async def request_switch_approval(ctx: RunContext, a: SwitchApprovalIn) -> dict[str, Any]:
        analysis = analysis_of(ctx, RenewalAnalysis)
        acct = account_of(analysis)
        quote = ctx.artifacts.get("quotes", {}).get(a.quote_id)
        if quote is None:
            raise ToolError("unknown quote: prepare one with portal_prepare_switch first")
        if quote.get("status") != "draft":
            raise ToolError(f"quote {a.quote_id} is {quote.get('status')}, not draft")
        chosen = next((p for p in analysis.plans if p.name == quote["plan"]), None)
        current = analysis.current
        saving = (
            (current.annual - chosen.annual)
            if current and chosen and current.annual and chosen.annual
            else None
        )
        args = ConfirmSwitchIn(
            supplier=acct.key, account=acct.account, quote_id=a.quote_id
        ).model_dump(mode="json")
        estimate = quote.get("annual_estimate")
        portal_price = cash(Decimal(str(estimate))) if estimate else "n/a"
        display = (
            f"Switch {acct.display} account {acct.account} from {current.name if current else '?'}"
            f" to {quote['plan']} (quote {a.quote_id}). Portal estimate"
            f" {portal_price}"
            f" a year; Hearth's own estimate {cash(chosen.annual if chosen else None)};"
            f" saving about {cash(saving)} a year."
        )
        approval = svc.approvals.request(
            ctx.run_id, "portal_confirm_switch", args, switch_why(analysis, chosen, saving), display
        )
        ctx.artifacts.setdefault("approvals", []).append(approval.id)
        ctx.emit(
            "approval_requested",
            Actor.POLICY,
            approval_id=approval.id,
            tool="portal_confirm_switch",
            display=display,
        )
        return {"approval_id": approval.id, "status": approval.status, "what": display}

    async def portal_confirm_switch(ctx: RunContext, a: ConfirmSwitchIn) -> dict[str, Any]:
        async with svc.http_client(ctx) as client:
            return await call_json(
                client, "POST", f"{portal_base(a.supplier)}/quotes/{a.quote_id}/confirm"
            )

    return [
        ToolSpec(
            "portal_get_account",
            R,
            "Read this account on the supplier's portal: current plan and the plans on offer.",
            NoArgs,
            portal_get_account,
            retries=2,
        ),
        ToolSpec(
            "portal_prepare_switch",
            X,
            "Prepare (not confirm) a switch to one of the offered"
            " plans. Creates a draft quote that can be cancelled; nothing is paid.",
            PrepareIn,
            portal_prepare_switch,
        ),
        ToolSpec(
            "portal_get_quote",
            R,
            "Read a draft quote back from the portal to check it.",
            QuoteIn,
            portal_get_quote,
            retries=2,
        ),
        ToolSpec(
            "request_switch_approval",
            C,
            "Ask the household to approve confirming a draft"
            " quote. A person decides later; this does not switch anything.",
            SwitchApprovalIn,
            request_switch_approval,
        ),
        ToolSpec(
            "portal_confirm_switch",
            IRR,
            "Confirm a switch (irreversible).",
            ConfirmSwitchIn,
            portal_confirm_switch,
            timeout_s=20,
        ),
    ]
