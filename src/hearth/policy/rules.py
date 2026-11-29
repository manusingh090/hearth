"""Standing rules: the household's written permission for routine actions.

A rule says, for example: "pay Larkfield Mobile's bill by myself, up to £40, when it
is within 25% of what we usually pay, once a billing cycle, for the next year".
Rules are signed with the same secret as approvals, so a rule edited in the database
stops working. They expire, a person can revoke them at any time, and the spending
limits for automatic payments (config/limits.toml [auto]) suspend every rule when hit.

A rule never acts by itself. When a routine bill arrives, code checks it against the
rule (agent/autopilot.py) and, only if every check passes, creates the single-use
approval a person would have given, marked "approved by standing rule R". The same
policy engine, hard payment caps and kill switch then apply.
"""

from __future__ import annotations

import builtins
import hashlib
import hmac
import sqlite3
import threading
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from hearth.clock import Clock, iso, new_id, parse_iso, utcnow
from hearth.jsonutil import canonical_json

RULE_ACTIONS = {"bank_pay_bill": "pay the bill"}
CYCLE_DAYS = 25  # "once a billing cycle": no second automatic payment within this

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
    id TEXT PRIMARY KEY, action TEXT NOT NULL, payee TEXT NOT NULL, max_pence INTEGER NOT NULL,
    within_pct INTEGER NOT NULL, once_per_cycle INTEGER NOT NULL, created_at TEXT NOT NULL,
    created_by TEXT NOT NULL, expires_at TEXT NOT NULL, sig TEXT NOT NULL,
    status TEXT NOT NULL, status_at TEXT, status_by TEXT, basis_pence INTEGER
);
CREATE TABLE IF NOT EXISTS rule_uses (
    id TEXT PRIMARY KEY, rule_id TEXT NOT NULL, approval_id TEXT, run_id TEXT,
    payee TEXT NOT NULL, amount_pence INTEGER NOT NULL, at TEXT NOT NULL
);
"""


class RuleError(ValueError):
    pass


@dataclass(frozen=True)
class AutoLimits:
    """Spending limits for payments made under standing rules, on top of the hard caps."""

    per_payee_month: Decimal = Decimal("150")
    daily: Decimal = Decimal("150")
    weekly: Decimal = Decimal("250")
    monthly: Decimal = Decimal("400")

    @classmethod
    def from_toml(cls, path: Path) -> AutoLimits:
        if not Path(path).exists():
            return cls()
        data = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("auto", {})
        d = cls()
        return cls(
            per_payee_month=Decimal(str(data.get("per_payee_month", d.per_payee_month))),
            daily=Decimal(str(data.get("daily", d.daily))),
            weekly=Decimal(str(data.get("weekly", d.weekly))),
            monthly=Decimal(str(data.get("monthly", d.monthly))),
        )


@dataclass(frozen=True)
class Rule:
    id: str
    action: str
    payee: str
    max_pence: int
    within_pct: int
    once_per_cycle: bool
    created_at: str
    created_by: str
    expires_at: str
    sig: str
    status: str
    status_at: str | None = None
    status_by: str | None = None
    # The bill the household was looking at when it made the rule: the first "usual
    # amount" for a payee with no payment history yet.
    basis_pence: int | None = None

    def signed_fields(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("sig", "status", "status_at", "status_by"):
            d.pop(k)
        if d["basis_pence"] is None:  # rules made before there was a basis
            d.pop("basis_pence")
        return d

    def describe(self, display: str | None = None) -> str:
        from hearth.validate.common import cash, money

        cycle = ", once a billing cycle" if self.once_per_cycle else ""
        return (
            f"Hearth pays {display or self.payee}'s bills by itself, up to"
            f" {cash(money(self.max_pence / 100))}, when within {self.within_pct}% of the usual"
            f" amount{cycle}, until {self.expires_at[:10]}"
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("sig")
        d["max"] = f"{self.max_pence / 100:.2f}"
        return d


class RuleStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        secret: str | None,
        max_single_payment: Decimal,
        limits: AutoLimits | None = None,
        now: Clock = utcnow,
        on_change: Callable[[Rule, str, str], object] | None = None,
    ):
        self._conn = conn
        self._secret = secret.encode() if secret else None
        self._max_single = max_single_payment
        self.limits = limits or AutoLimits()
        self._now = now
        self._lock = threading.Lock()
        # Told of every rule made, revoked, enabled or suspended (rule, change, by), after
        # it is stored: Services writes it to the hash-chained control log.
        self.on_change = on_change
        conn.executescript(SCHEMA)
        if "basis_pence" not in {r[1] for r in conn.execute("PRAGMA table_info(rules)")}:
            conn.execute("ALTER TABLE rules ADD COLUMN basis_pence INTEGER")

    # --- signing ----------------------------------------------------------------------

    def _sign(self, fields: dict[str, Any]) -> str:
        if self._secret is None:
            raise RuleError("HEARTH_APPROVAL_SECRET is not set: run `hearth init`")
        return hmac.new(self._secret, canonical_json(fields).encode(), hashlib.sha256).hexdigest()

    def signature_ok(self, rule: Rule) -> bool:
        if self._secret is None:
            return False
        return hmac.compare_digest(rule.sig, self._sign(rule.signed_fields()))

    # --- writing ------------------------------------------------------------------------

    def create(
        self,
        action: str,
        payee: str,
        max_amount: Decimal,
        within_pct: int = 25,
        once_per_cycle: bool = True,
        days: int = 365,
        by: str = "human",
        basis: Decimal | None = None,
    ) -> Rule:
        if action not in RULE_ACTIONS:
            raise RuleError(f"standing rules cover {', '.join(RULE_ACTIONS)} only")
        max_amount = Decimal(str(max_amount))
        if max_amount <= 0:
            raise RuleError("the most it may pay must be above zero")
        if max_amount > self._max_single:
            raise RuleError(
                f"{max_amount} is over the hard cap of {self._max_single} for any one payment"
            )
        if not 0 <= int(within_pct) <= 100:
            raise RuleError("within must be a percentage from 0 to 100")
        if not 1 <= int(days) <= 730:
            raise RuleError("a rule lasts from 1 day to 2 years")
        now = self._now()
        fields: dict[str, Any] = {
            "id": new_id("rule", now),
            "action": action,
            "payee": payee,
            "max_pence": int((max_amount * 100).to_integral_value()),
            "within_pct": int(within_pct),
            "once_per_cycle": bool(once_per_cycle),
            "created_at": iso(now),
            "created_by": by,
            "expires_at": iso(now + timedelta(days=int(days))),
        }
        if basis is not None:
            fields["basis_pence"] = int((Decimal(str(basis)) * 100).to_integral_value())
        sig = self._sign(fields)
        with self._lock:
            self._conn.execute(
                "INSERT INTO rules (id, action, payee, max_pence, within_pct, once_per_cycle,"
                " created_at, created_by, expires_at, sig, status, basis_pence) VALUES"
                " (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    fields["id"],
                    action,
                    payee,
                    fields["max_pence"],
                    fields["within_pct"],
                    int(fields["once_per_cycle"]),
                    fields["created_at"],
                    by,
                    fields["expires_at"],
                    sig,
                    fields.get("basis_pence"),
                ),
            )
        return self._changed(self.get(fields["id"]), "created", by)

    def _changed(self, rule: Rule, change: str, by: str) -> Rule:
        if self.on_change is not None:
            self.on_change(rule, change, by)
        return rule

    def _set_status(self, rule_id: str, status: str, by: str, only_from: tuple[str, ...]) -> Rule:
        rule = self.get(rule_id)
        if rule.status not in only_from:
            raise RuleError(f"{rule_id} is {rule.status}")
        with self._lock:
            self._conn.execute(
                "UPDATE rules SET status = ?, status_at = ?, status_by = ? WHERE id = ?",
                (status, iso(self._now()), by, rule_id),
            )
        change = {"revoked": "revoked", "active": "enabled", "suspended": "suspended"}[status]
        return self._changed(self.get(rule_id), change, by)

    def revoke(self, rule_id: str, by: str = "human") -> Rule:
        return self._set_status(rule_id, "revoked", by, ("active", "suspended"))

    def enable(self, rule_id: str, by: str = "human") -> Rule:
        """Turn a suspended rule back on (after a spending limit was hit)."""
        return self._set_status(rule_id, "active", by, ("suspended",))

    def suspend_all(self, by: str) -> list[str]:
        ids = [r.id for r in self.list("active")]
        for rid in ids:
            self._set_status(rid, "suspended", by, ("active",))
        return ids

    def record_use(self, rule: Rule, approval_id: str, run_id: str, amount_pence: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO rule_uses (id, rule_id, approval_id, run_id, payee, amount_pence, at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    new_id("use"),
                    rule.id,
                    approval_id,
                    run_id,
                    rule.payee,
                    amount_pence,
                    iso(self._now()),
                ),
            )

    # --- reading --------------------------------------------------------------------------

    def _row(self, row: sqlite3.Row) -> Rule:
        d = dict(row)
        d["once_per_cycle"] = bool(d["once_per_cycle"])
        return Rule(**d)

    def get(self, rule_id: str) -> Rule:
        row = self._conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
        if row is None:
            raise RuleError(f"no rule {rule_id}")
        return self._row(row)

    def list(self, status: str | None = None) -> list[Rule]:
        sql, params = "SELECT * FROM rules", ()
        if status:
            sql, params = sql + " WHERE status = ?", (status,)  # type: ignore[assignment]
        return [self._row(r) for r in self._conn.execute(sql + " ORDER BY created_at", params)]

    def usable(self, action: str, payee: str) -> tuple[Rule | None, str]:
        """The rule that covers this action and payee, or why there is none."""
        found = [r for r in self.list() if r.action == action and r.payee == payee]
        if not found:
            return None, "no standing rule for this payee"
        reasons = []
        for rule in reversed(found):
            if rule.status != "active":
                reasons.append(f"{rule.id} is {rule.status}")
            elif parse_iso(rule.expires_at) <= self._now():
                reasons.append(f"{rule.id} expired on {rule.expires_at[:10]}")
            elif not self.signature_ok(rule):
                reasons.append(f"{rule.id} has a bad signature (edited outside Hearth?)")
            else:
                return rule, ""
        return None, "; ".join(reasons)

    def uses(
        self, payee: str | None = None, since: datetime | None = None
    ) -> builtins.list[dict[str, Any]]:
        sql = "SELECT * FROM rule_uses WHERE 1 = 1"
        params: builtins.list[str] = []
        if payee:
            sql += " AND payee = ?"
            params.append(payee)
        if since:
            sql += " AND at >= ?"
            params.append(iso(since))
        return [dict(r) for r in self._conn.execute(sql + " ORDER BY at", params)]

    def spent(self, since: datetime, payee: str | None = None) -> Decimal:
        return Decimal(sum(u["amount_pence"] for u in self.uses(payee, since))) / 100
