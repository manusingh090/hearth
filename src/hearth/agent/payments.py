"""Paying a bill exactly once, whatever goes wrong in between.

- **One key per bill payment.** The first approval's id is the payment's idempotency key.
  A retry (a fresh approval after a failure) carries the same key, so the bank refuses
  to pay it twice, even if the first attempt went through before its reply was lost.
- **Ask the bank before asking the household again.** After a failed attempt, Hearth
  looks the key up at the bank. Paid after all: the bill is settled and no retry is
  offered. Not paid: a retry is offered, with the same key.
- **The bill is found by what is paid**, not by which run asked for it: the open bill
  with this payee, amount and reference. A retry approved in a later run settles it too.
- **A payment the bank confirms counts against the hard caps**, even when the call that
  made it never returned.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from hearth.ledger import Ledger, pence

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth
    from hearth.policy.approvals import Approval
    from hearth.runtime.run import RunContext

SCHEMA = """
CREATE TABLE IF NOT EXISTS payment_keys (approval_id TEXT PRIMARY KEY, key TEXT NOT NULL);
"""


def payment_key(conn: sqlite3.Connection, approval: Approval) -> str:
    """The bank key for this approval: its own id, or the first attempt's if it is a retry."""
    conn.executescript(SCHEMA)
    row = conn.execute(
        "SELECT key FROM payment_keys WHERE approval_id = ?", (approval.id,)
    ).fetchone()
    return str(row[0]) if row else approval.id


def carry_key(conn: sqlite3.Connection, retry_id: str, key: str) -> None:
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR REPLACE INTO payment_keys (approval_id, key) VALUES (?, ?)", (retry_id, key)
    )


def open_bill(ledger: Ledger, args: dict[str, Any]) -> dict[str, Any] | None:
    """The open bill this payment is for: same payee and amount, and the same reference
    when the bill has one."""
    amount = Decimal(str(args.get("amount", "0")))
    rows = ledger.rows(
        "bills",
        "status = 'due' AND account_key = ? AND printed_total_pence = ?",
        (str(args.get("payee", "")), pence(amount)),
    )
    reference = str(args.get("reference", ""))
    for row in rows:
        if not row.get("bill_reference") or row["bill_reference"] == reference:
            return row
    return None


async def bank_has(hearth: Hearth, ctx: RunContext, key: str) -> dict[str, Any] | None:
    """Ask the bank (read only, through the executor) whether it took this key.
    Returns the payment, {} if it did not, or None if the bank could not be asked."""
    ctx.scope = ctx.scope | {"bank_find_payment"}
    found = await hearth.services.executor.call(ctx, "bank_find_payment", {"key": key})
    if not found.ok:
        return None
    data = found.data or {}
    return dict(data.get("payment") or {}) if data.get("found") else {}


def settle(
    hearth: Hearth, run_id: str, tool: str, args: dict[str, Any], now: datetime
) -> dict[str, Any] | None:
    """The bank confirmed a payment whose call never returned: mark the bill paid and count
    the money against the caps. Returns the bill, if one was open."""
    bill = open_bill(hearth.ledger, args)
    if bill is not None:
        hearth.ledger.update("bills", bill["id"], status="paid")
    hearth.services.payments.record(run_id, tool, Decimal(str(args["amount"])), now)
    return bill
