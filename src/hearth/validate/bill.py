"""Bills: does the arithmetic hold, is it ours, is it already paid, what changed."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from hearth.extract.schemas import BillFacts
from hearth.household import Account, AccountMatch, Household, norm_ref
from hearth.ledger import Ledger, pence
from hearth.validate.common import (
    CENT,
    Finding,
    cash,
    currency_symbol,
    money,
    parse_date,
    to_jsonable_money,
)

UNUSUAL_CHANGE = Decimal("0.30")


@dataclass
class BillAnalysis:
    account: Account | None
    match: AccountMatch
    printed_total: Decimal | None
    items_sum: Decimal | None
    computed_total: Decimal | None
    arithmetic_ok: bool
    due_date: date | None
    previous_total: Decimal | None
    paid_by: list[dict[str, Any]]
    action: str
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_key": self.account.key if self.account else None,
            "printed_total": to_jsonable_money(self.printed_total),
            "line_items_sum": to_jsonable_money(self.items_sum),
            "computed_total": to_jsonable_money(self.computed_total),
            "arithmetic_ok": self.arithmetic_ok,
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "previous_total": to_jsonable_money(self.previous_total),
            "matching_bank_payments": self.paid_by,
            "action": self.action,
        }


def analyse_bill(
    facts: BillFacts, household: Household, ledger: Ledger, today: date
) -> BillAnalysis:
    findings: list[Finding] = []
    reference = facts.account_reference
    if reference and facts.bill_reference and norm_ref(reference) == norm_ref(facts.bill_reference):
        # The bill's own number is not an account number: don't hold it against the match.
        reference = None
        findings.append(
            Finding(
                "reference_is_bill_number",
                "info",
                "the only reference on the bill is the bill's own number, not an account number",
            )
        )
    match = household.match(facts.supplier_name, reference)
    account = match.account
    if account is None:
        findings.append(Finding("not_our_account", "error", match.problem or "no matching account"))
    elif match.problem and "is not our account" in match.problem:
        findings.append(Finding("account_match_uncertain", "error", match.problem))

    items = [money(i.amount) for i in facts.line_items]
    known = [i for i in items if i is not None]
    items_sum = sum(known, Decimal("0")).quantize(CENT) if known else None
    subtotal = money(facts.subtotal)
    tax = money(facts.tax_amount)
    printed = money(facts.total_due)
    ok = True

    if items_sum is not None and subtotal is not None and items_sum != subtotal:
        ok = False
        findings.append(
            Finding(
                "line_items_mismatch",
                "error",
                f"line items add up to {cash(items_sum)} but the subtotal says {cash(subtotal)}",
            )
        )
    base = subtotal if subtotal is not None else items_sum
    if facts.tax_rate_percent is not None and base is not None and tax is not None:
        expected_tax = (base * Decimal(str(facts.tax_rate_percent)) / 100).quantize(CENT)
        if abs(expected_tax - tax) > CENT:
            ok = False
            findings.append(
                Finding(
                    "tax_mismatch",
                    "error",
                    f"tax at {facts.tax_rate_percent:g}% of {cash(base)} is {cash(expected_tax)},"
                    f" bill says {cash(tax)}",
                )
            )
    computed = (base + (tax or Decimal("0"))).quantize(CENT) if base is not None else None
    if printed is None:
        ok = False
        findings.append(Finding("no_total", "error", "no total due could be read"))
    elif computed is not None and computed != printed:
        ok = False
        findings.append(
            Finding(
                "total_mismatch",
                "error",
                f"total due is printed as {cash(printed)} but the items add up to {cash(computed)}",
            )
        )

    start, end = parse_date(facts.period_start), parse_date(facts.period_end)
    if start and end and start > end:
        ok = False
        findings.append(Finding("period_invalid", "error", "billing period ends before it starts"))

    due = parse_date(facts.due_date)
    if due is None:
        findings.append(Finding("no_due_date", "warn", "no valid due date"))
    elif due < today:
        findings.append(Finding("overdue", "warn", f"due date {due} has passed"))

    previous = None
    if account is not None:
        past = sorted(household.past_bills(account.key), key=lambda b: b.get("period_end", ""))
        if past:
            previous = money(past[-1].get("total"))
        if previous and printed:
            change = (printed - previous) / previous
            if abs(change) > UNUSUAL_CHANGE:
                findings.append(
                    Finding(
                        "unusual_change",
                        "warn",
                        f"{cash(printed)} is {change:+.0%} on the last bill ({cash(previous)})",
                    )
                )
    if facts.currency and facts.currency.upper() not in (
        household.currency,
        currency_symbol().strip(),
    ):
        findings.append(
            Finding(
                "currency",
                "warn",
                f"bill is in {facts.currency}, household uses {household.currency}",
            )
        )

    paid_by: list[dict[str, Any]] = []
    if account is not None and printed is not None:
        words = [w for w in account.display.split() if len(w) > 3]
        # A payment only counts if it was made after the billing period ended.
        since = facts.period_end or facts.period_start
        paid_by = ledger.find_payment(pence(printed) or 0, words, since=since)

    if account is None or any(f.code == "account_match_uncertain" for f in findings):
        action = "review"
    elif not ok:
        action = "dispute"
    elif paid_by:
        action = "already_paid"
    elif account.pay_by_bank and due is not None:
        action = "pay"
    else:
        action = "remind"
    return BillAnalysis(
        account, match, printed, items_sum, computed, ok, due, previous, paid_by, action, findings
    )
