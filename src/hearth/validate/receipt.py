"""Grocery receipts: check the till's maths and watch prices, in code.

- The item lines must add up to the printed total. If the total is higher, the
  household was overcharged and is told how much to ask back.
- Each item is compared with the last time the household bought it at the same shop;
  a higher unit price is reported as a price rise.
- Grocery spending against the monthly budget is checked from the bank exports by the
  follow-ups (agent/followup.py), because the bank is the record of what was paid.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hearth.extract.schemas import ReceiptFacts
from hearth.ledger import Ledger, pence
from hearth.validate.common import CENT, Finding, cash, money, parse_date, to_jsonable_money

PRICE_RISE_MIN = Decimal("0.05")  # ignore rises under 5%


def item_key(name: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", name.casefold()).split())


@dataclass
class ReceiptAnalysis:
    store: str
    purchased: str | None
    items: list[dict[str, Any]]
    items_sum: Decimal | None
    printed_total: Decimal | None
    difference: Decimal | None
    price_rises: list[dict[str, Any]]
    action: str  # record | overcharged | review
    findings: list[Finding] = field(default_factory=list)
    account: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "store": self.store,
            "purchased": self.purchased,
            "items": len(self.items),
            "items_add_up_to": to_jsonable_money(self.items_sum),
            "printed_total": to_jsonable_money(self.printed_total),
            "overcharged_by": to_jsonable_money(self.difference),
            "price_rises": self.price_rises,
            "action": self.action,
        }


def analyse_receipt(facts: ReceiptFacts, ledger: Ledger) -> ReceiptAnalysis:
    findings: list[Finding] = []
    store = facts.store_name or "the shop"
    when = parse_date(facts.purchase_date)
    items: list[dict[str, Any]] = []
    for it in facts.items:
        line = money(it.line_total)
        unit = money(it.unit_price)
        qty = Decimal(str(it.quantity)) if it.quantity else None
        if line is None and unit is not None:
            line = (unit * (qty or 1)).quantize(CENT)
        if unit is None and line is not None and qty:
            unit = (line / qty).quantize(CENT)
        items.append({"name": it.name, "key": item_key(it.name), "unit": unit, "line": line})

    known = [i["line"] for i in items if i["line"] is not None]
    items_sum = sum(known, Decimal("0")) if known and len(known) == len(items) else None
    printed = money(facts.total)
    difference = None
    if printed is None or items_sum is None:
        findings.append(
            Finding("receipt_unreadable", "error", "the items or total could not be read")
        )
    elif printed > items_sum:
        difference = printed - items_sum
        findings.append(
            Finding(
                "receipt_overcharged",
                "error",
                f"the items add up to {cash(items_sum)} but the receipt charges {cash(printed)}",
            )
        )
    elif printed < items_sum:
        findings.append(
            Finding(
                "receipt_undercharged",
                "info",
                f"the items add up to {cash(items_sum)}, the receipt says {cash(printed)}"
                " (a discount not itemised?)",
            )
        )

    rises = []
    for item in items:
        if item["unit"] is None:
            continue
        before = ledger.last_price(store, item["key"])
        if before and before["unit_pence"] and pence(item["unit"]) > before["unit_pence"]:
            old = Decimal(before["unit_pence"]) / 100
            change = (item["unit"] - old) / old
            if change >= PRICE_RISE_MIN:
                rises.append(
                    {
                        "item": item["name"],
                        "was": to_jsonable_money(old),
                        "now": to_jsonable_money(item["unit"]),
                        "percent": round(float(change) * 100),
                        "last_bought": before["purchased"],
                    }
                )
                findings.append(
                    Finding(
                        "price_rise",
                        "info",
                        f"{item['name']}: {cash(old)} on {before['purchased']},"
                        f" now {cash(item['unit'])} (+{round(float(change) * 100)}%)",
                    )
                )

    if difference is not None:
        action = "overcharged"
    elif any(f.severity == "error" for f in findings):
        action = "review"
    else:
        action = "record"
    return ReceiptAnalysis(
        store,
        when.isoformat() if when else facts.purchase_date,
        items,
        items_sum,
        printed,
        difference,
        rises,
        action,
        findings,
    )
