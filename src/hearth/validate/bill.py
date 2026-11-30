"""Bills: does the arithmetic hold, is it ours, is it already paid, what changed."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from hearth.extract.schemas import BillFacts
from hearth.household import Account, AccountMatch, Household, norm_ref
from hearth.ledger import Ledger, payment_window, pence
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


_SUMMARY_ROWS = (
    ("subtotal", re.compile(r"\bsub\s*-?\s*total\b")),
    ("tax", re.compile(r"\b(?:vat|tax|gst)\b")),
    ("total", re.compile(r"\b(?:total|amount due|balance due|to pay)\b")),
)


def _summary_row(label: str) -> str | None:
    """Which stated figure a line item's label names, if any (subtotal before total)."""
    text = label.casefold()
    for kind, rx in _SUMMARY_ROWS:
        if rx.search(text):
            return kind
    return None


def amount_in_text(amount: Decimal, text: str) -> bool:
    """Is this amount written in the document? 1,231.54 / 1231.54 / 21.60; a whole amount
    may also be written without pence (249)."""
    forms = {f"{amount:,.2f}", f"{amount:.2f}"}
    if amount == amount.to_integral_value():
        forms |= {f"{int(amount):,}", str(int(amount))}
    flat = text.replace("\u00a0", " ")
    return any(re.search(rf"(?<![\d.,]){re.escape(form)}(?![\d]|[.,]\d)", flat) for form in forms)


SAME_BILL_DAYS = 7  # a reissued bill's dates move a little; next month's bill moves ~30 days


def same_bill_dates(
    row: dict[str, Any], start: date | None, end: date | None, due: date | None
) -> bool:
    """Do this ledger row's dates say it is the same bill: its period end, period start or
    due date within a week of this one's? A bill reissued with its period moved by a day
    (and a new reference) is still the same bill."""
    pairs = (
        (parse_date(row.get("period_end")), end),
        (parse_date(row.get("period_start")), start),
        (parse_date(row.get("due_date")), due),
    )
    return any(a and b and abs((a - b).days) <= SAME_BILL_DAYS for a, b in pairs)


OVERLAP_DAYS = 3  # back-to-back periods may share a boundary day or two; more is the same days


def overlap_days(row: dict[str, Any], start: date | None, end: date | None) -> int:
    """How many days this ledger row's billing period shares with start..end."""
    a, b = parse_date(row.get("period_start")), parse_date(row.get("period_end"))
    if not (a and b and start and end):
        return 0
    return max(0, (min(b, end) - max(a, start)).days + 1)


def overlapping_bills(
    rows: list[dict[str, Any]], start: date | None, end: date | None
) -> list[dict[str, Any]]:
    """Bills (of one account) that charge for more than OVERLAP_DAYS of the same days,
    whatever their amount: a corrected bill, or a second charge for the same days. Paying
    both would pay those days twice, so neither code nor a standing rule pays it alone."""
    return [r for r in rows if overlap_days(r, start, end) > OVERLAP_DAYS]


def unsure_why(txn: dict[str, Any], window: tuple[str, str] | None, payee: str) -> str:
    """Why a bank payment might be a bill's but code won't say it is."""
    if txn.get("match") == "loose":
        return f'the bank line reads "{txn.get("description")}", not just {payee}'
    if window is None:
        return "the bill's dates don't say which payment is its"
    return "it was made after the due date"


DOUBTS = {
    "instruction_like_text": "text that reads like instructions to an AI",
    "hidden_content": "hidden text",
    "invisible_characters": "invisible characters",
    "form_in_document": "a form asking for details",
    "reply_to_mismatch": "replies going to a different domain",
    "parts_disagree": "plain-text and HTML versions that differ",
}


def analyse_bill(
    facts: BillFacts,
    household: Household,
    ledger: Ledger,
    today: date,
    visible_text: str | None = None,
    doubts: Sequence[str] = (),
    doc_sha: str | None = None,
    payment_requests: dict[tuple[str, str], str] | None = None,
) -> BillAnalysis:
    """`visible_text` is what a person sees in the document: the total must be in it.
    `doubts` are intake's flag codes: any of them means a person decides."""
    findings: list[Finding] = []
    needs_person = False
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

    subtotal = money(facts.subtotal)
    tax = money(facts.tax_amount)
    printed = money(facts.total_due)
    # A reader sometimes lists the bill's own Subtotal, VAT or Total rows as line items.
    # A row is set aside only when its label names one of those figures and its amount
    # is exactly that stated figure: the bill repeating itself, not a charge.
    stated = {"subtotal": subtotal, "tax": tax, "total": printed}
    charges, repeated = [], []
    for item in facts.line_items:
        amount = money(item.amount)
        kind = _summary_row(item.description)
        if kind is not None and amount is not None and amount == stated.get(kind):
            repeated.append(item.description)
        else:
            charges.append(amount)
    if repeated:
        findings.append(
            Finding(
                "summary_rows_set_aside",
                "info",
                "rows that repeat the bill's own figures were not counted as charges: "
                + ", ".join(repeated[:4]),
            )
        )
    known = [i for i in charges if i is not None]
    items_sum = sum(known, Decimal("0")).quantize(CENT) if known else None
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
                needs_person = True  # a big jump is never paid without a person
                findings.append(
                    Finding(
                        "unusual_change",
                        "warn",
                        f"{cash(printed)} is {change:+.0%} on the last bill ({cash(previous)}):"
                        " a person decides",
                    )
                )
    if (
        visible_text is not None
        and printed is not None
        and not amount_in_text(printed, visible_text)
    ):
        needs_person = True
        findings.append(
            Finding(
                "total_not_in_document",
                "error",
                f"the total {cash(printed)} that was read does not appear in the bill's text",
            )
        )
    flagged = [DOUBTS[d] for d in dict.fromkeys(doubts) if d in DOUBTS]
    if flagged:
        needs_person = True
        findings.append(
            Finding(
                "document_flagged",
                "warn",
                "the bill carries " + ", ".join(flagged) + ": a person decides",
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

    # Already paid? Only a bank debit of exactly this total, naming the supplier in full,
    # dated between the end of the billing period and the due date, and not the payment of
    # another bill. A payment that only might be this bill's goes to a person.
    paid_by: list[dict[str, Any]] = []
    if account is not None and printed is not None:
        window = payment_window(
            start.isoformat() if start else None,
            end.isoformat() if end else None,
            due.isoformat() if due else None,
        )
        found = ledger.find_payment(
            pence(printed) or 0, account.payee_names, None, account_no=account.account
        )
        paid_by = [
            r
            for r in found
            if r["match"] == "exact" and window and window[0] <= (r["date"] or "") <= window[1]
        ]
        unsure = [
            r for r in found if r not in paid_by and (not window or (r["date"] or "") >= window[0])
        ]
        if unsure and not paid_by:
            needs_person = True
            first = unsure[0]
            findings.append(
                Finding(
                    "bank_payment_unsure",
                    "warn",
                    f"a {cash(printed)} payment on {first['date']} may be this bill, but "
                    + unsure_why(first, window, account.display)
                    + ": a person decides",
                )
            )

    # The same bill again (a reminder copy, a re-sent email): look it up in the ledger
    # (from another document) and in payment approvals. By its bill reference when it has
    # one; without one, by supplier, amount and billing period (or due date).
    seen_before = None  # "paid" | "open"
    same: list[dict[str, Any]] = []
    same_period: list[dict[str, Any]] = []  # same supplier, amount and period (or due date)
    name = ""
    if account is not None and printed is not None and (start or end or due):
        same_period = [
            row
            for row in ledger.rows(
                "bills",
                "account_key = ? AND printed_total_pence = ?",
                (account.key, pence(printed)),
            )
            if not (doc_sha and row.get("doc_sha256") == doc_sha)
            and same_bill_dates(row, start, end, due)
        ]
    if account is not None and facts.bill_reference:
        name = f"bill {facts.bill_reference}"
        same = ledger.rows(
            "bills", "account_key = ? AND bill_reference = ?", (account.key, facts.bill_reference)
        )
        # The same bill again under another reference, or recorded earlier with none: same
        # supplier, amount and period. It could be a second, separate charge, so code doesn't
        # call it paid: a person decides, and the approval card says why.
        other = [r for r in same_period if (r.get("bill_reference") or "") != facts.bill_reference]
        if other:
            needs_person = True
            first = other[0]
            when = (
                f"{first.get('period_start')} to {first.get('period_end')}"
                if first.get("period_start") or first.get("period_end")
                else f"due {first.get('due_date')}"
            )
            findings.append(
                Finding(
                    "bill_same_period",
                    "warn",
                    f"a {account.display} bill for {cash(printed)} with nearly the same dates"
                    f" ({when}) was already"
                    + (
                        f" received as {first.get('bill_reference')}"
                        if first.get("bill_reference")
                        else " received without a reference"
                    )
                    + f" ({'paid' if first.get('status') == 'paid' else 'not paid yet'}):"
                    " the same bill again? A person decides",
                )
            )
    elif account is not None and same_period and printed is not None:
        when = f"{start} to {end}" if (start or end) else f"due {due}"
        name = f"the {account.display} bill for {cash(printed)} ({when})"
        same = same_period
    if account is not None and name:
        for row in same:
            if doc_sha and row.get("doc_sha256") == doc_sha:
                continue  # this same document, handled again
            seen_before = "paid" if row.get("status") == "paid" else (seen_before or "open")
        asked = (
            (payment_requests or {}).get((account.key, facts.bill_reference))
            if facts.bill_reference
            else None
        )
        if asked == "paid":
            seen_before = "paid"
        elif asked == "open" and seen_before is None:
            seen_before = "open"
        if seen_before == "paid":
            findings.append(
                Finding("bill_already_paid", "warn", f"{name} was already paid by Hearth")
            )
        elif seen_before == "open":
            needs_person = True
            findings.append(
                Finding(
                    "bill_seen_before",
                    "warn",
                    f"{name} was already received and is waiting: a person decides",
                )
            )

    # Another bill for the same days at a different amount (the same amount is the same
    # bill, above): a corrected bill, or a second charge. Paying both pays those days twice.
    if account is not None and start and end:
        handled = {r["id"] for r in same_period} | {r["id"] for r in same}
        overlaps = [
            r
            for r in overlapping_bills(
                ledger.rows("bills", "account_key = ?", (account.key,)), start, end
            )
            if r["id"] not in handled
            and not (doc_sha and r.get("doc_sha256") == doc_sha)
            and not (facts.bill_reference and r.get("bill_reference") == facts.bill_reference)
        ]
        if overlaps:
            needs_person = True
            first = overlaps[0]
            findings.append(
                Finding(
                    "bill_period_overlaps",
                    "warn",
                    f"a {account.display} bill for"
                    f" {cash(Decimal(first.get('printed_total_pence') or 0) / 100)}"
                    f" ({first.get('period_start')} to {first.get('period_end')},"
                    f" {'paid' if first.get('status') == 'paid' else 'not paid yet'}) already"
                    f" covers {overlap_days(first, start, end)} of these days: a corrected"
                    " bill, or a second charge for the same days? A person decides",
                )
            )

    if account is None or any(f.code == "account_match_uncertain" for f in findings):
        action = "review"
    elif not ok:
        action = "dispute"
    elif paid_by or seen_before == "paid":
        action = "already_paid"
    elif needs_person:
        action = "review"
    elif account.pay_by_bank and due is not None:
        action = "pay"
    else:
        action = "remind"
    return BillAnalysis(
        account, match, printed, items_sum, computed, ok, due, previous, paid_by, action, findings
    )
