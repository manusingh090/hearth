"""Hard limits from config/limits.toml. An approval cannot lift them."""

from __future__ import annotations

import sqlite3
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from hearth.clock import iso, new_id


class LimitExceeded(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Limits:
    currency: str = "GBP"
    max_single_payment: Decimal = Decimal("250.00")
    max_daily_payment: Decimal = Decimal("500.00")
    max_tool_calls: int = 40
    max_llm_calls: int = 20
    max_tokens: int = 200_000
    max_seconds: float = 300.0
    approval_ttl_minutes: int = 60
    max_emails_per_day: int = 10
    # Approving a payment of at least this much means retyping the amount (dashboard, CLI).
    confirm_above: Decimal = Decimal("100.00")

    @classmethod
    def from_toml(cls, path: Path) -> Limits:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        pay, run, apr = data.get("payments", {}), data.get("run", {}), data.get("approvals", {})
        d = cls()
        return cls(
            currency=str(pay.get("currency", d.currency)),
            max_single_payment=Decimal(str(pay.get("max_single", d.max_single_payment))),
            max_daily_payment=Decimal(str(pay.get("max_daily", d.max_daily_payment))),
            max_tool_calls=int(run.get("max_tool_calls", d.max_tool_calls)),
            max_llm_calls=int(run.get("max_llm_calls", d.max_llm_calls)),
            max_tokens=int(run.get("max_tokens", d.max_tokens)),
            max_seconds=float(run.get("max_seconds", d.max_seconds)),
            approval_ttl_minutes=int(apr.get("token_ttl_minutes", d.approval_ttl_minutes)),
            max_emails_per_day=int(data.get("mail", {}).get("max_per_day", d.max_emails_per_day)),
            confirm_above=Decimal(str(apr.get("retype_amount_from", d.confirm_above))),
        )


@dataclass
class RunBudget:
    limits: Limits
    tool_calls: int = 0
    llm_calls: int = 0
    tokens: int = 0
    started: float = field(default_factory=time.monotonic)

    def charge_tool_call(self) -> None:
        self.tool_calls += 1
        if self.tool_calls > self.limits.max_tool_calls:
            raise LimitExceeded(
                "tool_calls", f"run used more than {self.limits.max_tool_calls} tool calls"
            )

    def charge_llm(self, tokens: int) -> None:
        self.llm_calls += 1
        self.tokens += tokens
        if self.llm_calls > self.limits.max_llm_calls:
            raise LimitExceeded(
                "llm_calls", f"run used more than {self.limits.max_llm_calls} calls"
            )
        if self.tokens > self.limits.max_tokens:
            raise LimitExceeded("tokens", f"run used more than {self.limits.max_tokens} tokens")

    def check_time(self) -> None:
        if time.monotonic() - self.started > self.limits.max_seconds:
            raise LimitExceeded("time", f"run took longer than {self.limits.max_seconds:.0f}s")


def to_pence(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


class PaymentGuard:
    """Per-payment and per-day caps over everything paid in the sandbox."""

    def __init__(self, conn: sqlite3.Connection, limits: Limits):
        self._conn = conn
        self.limits = limits

    def paid_today(self, now: datetime) -> Decimal:
        day = now.date().isoformat()
        row = self._conn.execute(
            "SELECT COALESCE(SUM(amount_pence), 0) FROM payments"
            " WHERE substr(created_at, 1, 10) = ?",
            (day,),
        ).fetchone()
        return Decimal(row[0]) / 100

    def check(self, amount: Decimal, now: datetime) -> None:
        if amount <= 0:
            raise LimitExceeded("payment", "payment amount must be positive")
        if amount > self.limits.max_single_payment:
            raise LimitExceeded(
                "payment",
                f"{amount} exceeds the per-payment cap of {self.limits.max_single_payment}",
            )
        if self.paid_today(now) + amount > self.limits.max_daily_payment:
            raise LimitExceeded(
                "payment", f"would exceed the daily cap of {self.limits.max_daily_payment}"
            )

    def record(self, run_id: str, tool: str, amount: Decimal, now: datetime) -> None:
        self._conn.execute(
            "INSERT INTO payments (id, run_id, tool, amount_pence, currency, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (new_id("pay", now), run_id, tool, to_pence(amount), self.limits.currency, iso(now)),
        )


def retype_needed(approval_args: dict[str, Any], limits: Limits) -> Decimal | None:
    """A big payment is not one click: the amount to retype, or None for a small one."""
    raw = approval_args.get("amount")
    if raw is None:
        return None
    try:
        amount = Decimal(str(raw))
    except ArithmeticError:
        return None
    return amount if amount >= limits.confirm_above else None


def retyped_ok(expected: Decimal, typed: str | None) -> bool:
    if not typed:
        return False
    try:
        return Decimal(typed.replace(",", "").replace("\u00a3", "").strip()) == expected
    except ArithmeticError:
        return False
