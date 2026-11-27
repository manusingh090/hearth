"""The household Hearth works for: its accounts, contacts, requirements and history.

Loaded from fixtures/household/ (profile.toml and history.json). Documents are
matched to an account by supplier name and account reference; a document that
matches no account, or matches the name but not the reference, is not ours to act on.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_ALNUM = re.compile(r"[^a-z0-9]")


def norm_ref(text: str | None) -> str:
    return _ALNUM.sub("", (text or "").casefold())


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", text.casefold()) if len(w) > 2}


@dataclass(frozen=True)
class Account:
    key: str
    display: str
    kind: str
    account: str
    contact_email: str
    current_plan: str | None = None
    portal: bool = False
    pay_by_bank: bool = False
    requirements: dict[str, Any] = field(default_factory=dict)

    def name_score(self, name: str | None) -> int:
        """How many distinctive words of the supplier name match this account's name."""
        if not name:
            return 0
        generic = {"energy", "water", "broadband", "mobile", "home", "cover", "ltd", "limited"}
        mine = _words(self.display) | _words(self.key)
        theirs = _words(name)
        distinctive = (mine & theirs) - generic
        return len(distinctive) * 2 + len((mine & theirs) & generic)

    def ref_matches(self, ref: str | None) -> bool:
        return bool(ref) and norm_ref(ref) == norm_ref(self.account)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "display": self.display,
            "kind": self.kind,
            "account": self.account,
            "current_plan": self.current_plan,
            "contact_email": self.contact_email,
            "portal": self.portal,
            "pay_by_bank": self.pay_by_bank,
            "requirements": self.requirements,
        }


@dataclass(frozen=True)
class AccountMatch:
    account: Account | None
    by: str
    problem: str | None = None


@dataclass
class Household:
    name: str
    members: list[str]
    currency: str
    accounts: list[Account]
    history: dict[str, Any]

    @classmethod
    def load(cls, fixtures_dir: Path) -> Household:
        base = Path(fixtures_dir) / "household"
        profile = tomllib.loads((base / "profile.toml").read_text(encoding="utf-8"))
        history_file = base / "history.json"
        history = (
            json.loads(history_file.read_text(encoding="utf-8")) if history_file.exists() else {}
        )
        hh = profile.get("household", {})
        accounts = [
            Account(
                key=a["key"],
                display=a["display"],
                kind=a["kind"],
                account=str(a["account"]),
                contact_email=a["contact_email"],
                current_plan=a.get("current_plan"),
                portal=bool(a.get("portal", False)),
                pay_by_bank=bool(a.get("pay_by_bank", False)),
                requirements=dict(a.get("requirements", {})),
            )
            for a in profile.get("accounts", [])
        ]
        return cls(
            name=hh.get("name", "household"),
            members=list(hh.get("members", [])),
            currency=hh.get("currency", "GBP"),
            accounts=accounts,
            history=history,
        )

    def get(self, key: str) -> Account | None:
        return next((a for a in self.accounts if a.key == key), None)

    def match(self, supplier_name: str | None, reference: str | None) -> AccountMatch:
        """Find the household account a document belongs to, or say why not."""
        by_ref = [a for a in self.accounts if a.ref_matches(reference)]
        scored = sorted(
            ((a.name_score(supplier_name), a) for a in self.accounts), key=lambda p: -p[0]
        )
        best_score, best = scored[0] if scored else (0, None)
        if by_ref:
            acct = by_ref[0]
            if supplier_name and acct.name_score(supplier_name) == 0:
                return AccountMatch(
                    acct,
                    "reference",
                    f"account reference matches {acct.display} but the supplier name"
                    f" {supplier_name!r} does not",
                )
            return AccountMatch(acct, "reference+name" if supplier_name else "reference")
        if best is not None and best_score >= 2:
            if reference:
                return AccountMatch(
                    best,
                    "name",
                    f"supplier looks like {best.display} but reference {reference!r} is not"
                    f" our account {best.account}",
                )
            return AccountMatch(best, "name", "no account reference in the document")
        return AccountMatch(None, "none", f"no household account matches {supplier_name!r}")

    def contacts(self) -> dict[str, str]:
        return {a.key: a.contact_email for a in self.accounts}

    def annual_usage_kwh(self, key: str) -> float | None:
        usage = self.history.get("energy_usage_kwh", {}).get(key)
        if not usage:
            return None
        values = usage.get("kwh", [])[-12:]
        return float(sum(values)) if len(values) == 12 else None

    def past_bills(self, key: str) -> list[dict[str, Any]]:
        return [b for b in self.history.get("bills", []) if b.get("account") == key]
