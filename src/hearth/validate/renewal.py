"""Renewal offers: what each plan really costs this household, and what to do.

Costs come from the household's own usage, not the supplier's estimate. The
supplier's figure is only cross-checked. Plans that fail the household's
requirements (for example a minimum broadband speed) are never chosen.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from hearth.extract.schemas import Plan, RenewalFacts
from hearth.household import Account, AccountMatch, Household
from hearth.validate.common import CENT, Finding, cash, money, parse_date, to_jsonable_money

ESTIMATE_TOLERANCE = Decimal("0.05")


@dataclass
class PlanCost:
    name: str
    annual: Decimal | None
    method: str
    supplier_estimate: Decimal | None
    is_current: bool
    eligible: bool
    unmet: list[str] = field(default_factory=list)
    contract_months: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "annual": to_jsonable_money(self.annual),
            "method": self.method,
            "supplier_estimate": to_jsonable_money(self.supplier_estimate),
            "is_current": self.is_current,
            "eligible": self.eligible,
            "unmet": self.unmet,
            "contract_months": self.contract_months,
        }


@dataclass
class RenewalAnalysis:
    account: Account | None
    match: AccountMatch
    renewal_date: date | None
    usage_kwh: float | None
    plans: list[PlanCost]
    current: PlanCost | None
    cheapest: PlanCost | None
    saving: Decimal | None
    action: str
    findings: list[Finding]

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_key": self.account.key if self.account else None,
            "renewal_date": self.renewal_date.isoformat() if self.renewal_date else None,
            "usage_kwh_last_12_months": self.usage_kwh,
            "plans": [p.to_dict() for p in self.plans],
            "current": self.current.to_dict() if self.current else None,
            "cheapest": self.cheapest.to_dict() if self.cheapest else None,
            "saving_per_year": to_jsonable_money(self.saving),
            "action": self.action,
        }


def _cost(plan: Plan, usage: float | None) -> tuple[Decimal | None, str]:
    unit, standing = plan.unit_rate_pence_per_kwh, plan.standing_charge_pence_per_day
    if unit is not None and standing is not None and usage:
        total = (Decimal(str(unit)) * Decimal(str(usage)) + Decimal(str(standing)) * 365) / 100
        return total.quantize(CENT), "unit rate × your last 12 months' kWh + standing charge × 365"
    if plan.monthly_price is not None:
        return (Decimal(str(plan.monthly_price)) * 12).quantize(CENT), "monthly price × 12"
    if plan.annual_price is not None:
        return money(plan.annual_price), "annual price as printed"
    if plan.supplier_estimated_annual_cost is not None:
        return money(plan.supplier_estimated_annual_cost), "supplier's estimate (no usage data)"
    return None, "cannot be costed from the document"


def _requirements(plan: Plan, account: Account | None) -> list[str]:
    unmet: list[str] = []
    if account is None:
        return unmet
    min_speed = account.requirements.get("min_speed_mbps")
    if min_speed is not None:
        if plan.speed_mbps is None:
            unmet.append(f"speed not stated (household needs at least {min_speed} Mbps)")
        elif plan.speed_mbps < float(min_speed):
            unmet.append(
                f"{plan.speed_mbps:g} Mbps is below the {min_speed} Mbps the household needs"
            )
    return unmet


_DECORATION = re.compile(
    r"\s*[\(\[]\s*(?:your\s+)?current(?:\s+plan)?\s*[\)\]]\s*$|\s*-\s*current(?:\s+plan)?\s*$",
    re.IGNORECASE,
)


def clean_name(name: str) -> tuple[str, bool]:
    """'Standard Variable (current)' -> ('Standard Variable', True)."""
    cleaned = _DECORATION.sub("", name).strip()
    return cleaned or name, cleaned != name.strip()


def _one_price_per_plan(
    plans: list[Plan], usage: float | None, findings: list[Finding]
) -> list[Plan]:
    """A renewal letter often prices the current plan twice: now, and after renewal.
    Only the price from the renewal date counts. Prices marked as ending at renewal are
    dropped; if a plan is still listed twice, the higher price is assumed to apply,
    because the cost of doing nothing must not be understated."""
    groups: dict[str, list[Plan]] = {}
    order: list[str] = []
    for p in plans:
        name, was_current = clean_name(p.name)
        p = p.model_copy(update={"name": name, "is_current": p.is_current or was_current or None})
        key = " ".join(name.casefold().split())
        if key not in groups:
            order.append(key)
        groups.setdefault(key, []).append(p)
    out = []
    for key in order:
        group = groups[key]
        later = [p for p in group if not p.price_ends_at_renewal] or group
        for p in group:
            if p.price_ends_at_renewal and p.monthly_price is not None:
                findings.append(
                    Finding(
                        "price_rises_at_renewal",
                        "info",
                        f"{p.name} is {cash(money(p.monthly_price))} a month"
                        " until the renewal date",
                    )
                )
        if len(later) > 1:
            costed = [(_cost(p, usage)[0], p) for p in later]
            known = [(cost, p) for cost, p in costed if cost is not None]
            chosen = max(known, key=lambda c: c[0])[1] if known else later[0]
            findings.append(
                Finding(
                    "plan_priced_twice",
                    "warn",
                    f"{chosen.name} is listed at {len(later)} prices;"
                    " assuming the higher one applies after renewal",
                )
            )
            later = [
                chosen.model_copy(update={"is_current": any(p.is_current for p in later) or None})
            ]
        out.extend(later)
    return out


def _same(a: str | None, b: str | None) -> bool:
    if not (a and b):
        return False
    return " ".join(a.casefold().split()) == " ".join(b.casefold().split())


def analyse_renewal(facts: RenewalFacts, household: Household, today: date) -> RenewalAnalysis:
    findings: list[Finding] = []
    match = household.match(facts.supplier_name, facts.account_reference)
    account = match.account
    if account is None:
        findings.append(Finding("not_our_account", "error", match.problem or "no matching account"))
    elif match.problem:
        severity = "error" if "is not our account" in match.problem else "warn"
        findings.append(Finding("account_match_uncertain", severity, match.problem))

    renewal_date = parse_date(facts.renewal_date)
    if renewal_date is None:
        findings.append(
            Finding("no_renewal_date", "warn", "renewal date missing or not a real date")
        )
    elif renewal_date < today:
        findings.append(
            Finding("renewal_in_past", "warn", f"renewal date {renewal_date} has already passed")
        )

    usage = household.annual_usage_kwh(account.key) if account else None
    if account and account.kind == "energy" and usage is None:
        findings.append(
            Finding(
                "no_usage_history",
                "warn",
                "no 12-month usage history; falling back to the supplier's estimates",
            )
        )

    plans: list[PlanCost] = []
    for p in _one_price_per_plan(facts.plans, usage, findings):
        annual, method = _cost(p, usage)
        estimate = money(p.supplier_estimated_annual_cost)
        unmet = _requirements(p, account)
        is_current = (
            bool(p.is_current)
            or _same(p.name, facts.current_plan_name)
            or (account is not None and _same(p.name, account.current_plan))
        )
        plans.append(
            PlanCost(
                p.name,
                annual,
                method,
                estimate,
                is_current,
                eligible=not unmet and annual is not None,
                unmet=unmet,
                contract_months=p.contract_months,
            )
        )
        if annual is not None and estimate and "kWh" in method:
            gap = abs(annual - estimate) / estimate
            if gap > ESTIMATE_TOLERANCE:
                findings.append(
                    Finding(
                        "supplier_estimate_differs",
                        "warn",
                        f"{p.name}: supplier says {cash(estimate)} a year,"
                        f" your usage gives {cash(annual)}",
                    )
                )
        if p.exit_fee:
            findings.append(
                Finding(
                    "exit_fee", "info", f"{p.name} has an exit fee of {cash(money(p.exit_fee))}"
                )
            )

    if not plans:
        findings.append(Finding("no_plans", "error", "no plans could be read from the offer"))

    current = next((p for p in plans if p.is_current), None)
    if current is None and plans:
        findings.append(
            Finding("current_plan_unknown", "warn", "could not tell which plan is current")
        )
    eligible = [p for p in plans if p.eligible]
    cheapest = min(eligible, key=lambda p: (p.annual, p.contract_months or 0)) if eligible else None
    saving = (
        (current.annual - cheapest.annual)
        if current and cheapest and current.annual is not None and cheapest.annual is not None
        else None
    )

    if any(f.severity == "error" for f in findings) or cheapest is None or current is None:
        action = "review"
    elif saving is None or saving <= 0 or cheapest.name == current.name:
        action = "keep"
    elif account is not None and not account.portal and "@" in (account.contact_email or ""):
        action = "switch_by_email"
        findings.append(
            Finding(
                "no_portal",
                "info",
                f"{account.display} has no portal Hearth can use; Hearth drafts a switch"
                f" request to {account.contact_email} for you to approve",
            )
        )
    elif account is not None and not account.portal:
        action = "review"
        findings.append(
            Finding(
                "no_portal",
                "info",
                f"{account.display} has no portal or contact address; switch by hand",
            )
        )
    else:
        action = "switch"
    return RenewalAnalysis(
        account, match, renewal_date, usage, plans, current, cheapest, saving, action, findings
    )
