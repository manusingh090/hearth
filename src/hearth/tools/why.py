"""The reason an approval card shows, written by code from its own checks.

The planner's sentence is in the trace (its tool call), but the card a person approves
from says what code verified: they decide on facts, not on the model's words.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from hearth.validate.common import cash


def _notes(analysis: Any) -> str:
    notes = [
        f.message
        for f in getattr(analysis, "findings", [])
        if getattr(f, "severity", "info") in ("warn", "error")
    ]
    return (" Notes: " + "; ".join(notes[:3]) + ".") if notes else ""


def bill_why(a: Any) -> str:
    parts = [
        f"the printed total {cash(a.printed_total)} appears in the bill's own text"
        " and its line items and tax add up to it"
    ]
    if a.due_date:
        parts.append(f"due {a.due_date}")
    if a.previous_total is not None:
        parts.append(f"last bill {cash(a.previous_total)}")
    return "Checked in code: " + "; ".join(parts) + "." + _notes(a)


def switch_why(a: Any, chosen: Any, saving: Decimal | None) -> str:
    current = a.current
    parts = []
    if chosen is not None and chosen.annual is not None:
        parts.append(
            f"{chosen.name} costs {cash(chosen.annual)} a year, priced from your own usage"
            f" ({chosen.method})"
        )
    if saving is not None and current is not None:
        parts.append(f"{cash(saving)} a year less than {current.name}")
    if chosen is not None and chosen.eligible:
        parts.append("it meets your requirements")
    return "Checked in code: " + "; ".join(parts) + "." + _notes(a)


def send_why(analysis: Any, to: str, account_name: str) -> str:
    return (
        f"To {to}, {account_name}'s registered address (code checks the recipient). Read the"
        " email before approving: the planner wrote its wording." + _notes(analysis)
    )
