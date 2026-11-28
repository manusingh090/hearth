"""Supplier replies: close the loop on a switch Hearth asked for by email.

When Hearth emails a supplier to ask for a plan change (real mode, or any account with
no portal), the renewal stays "switch requested" until the supplier answers. This reads
the answer, in code:

- it must come from the account's registered email domain, about our account number;
- it must be about an open request, and confirm the same plan Hearth asked for.

Only then is the switch recorded as done. A refusal, a different plan, a stranger's
address or an unclear reply goes to the household instead. Nothing here moves money:
the worst a forged reply can do is change a status the household can see and check.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hearth.extract.schemas import ReplyFacts
from hearth.household import Account, AccountMatch, Household
from hearth.ledger import Ledger
from hearth.validate.common import Finding, parse_date


@dataclass
class ReplyAnalysis:
    account: Account | None
    match: AccountMatch
    request: dict[str, Any] | None
    plan: str | None
    effective_date: str | None
    action: str  # confirm | refused | review | file
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_key": self.account.key if self.account else None,
            "open_request": (
                {
                    "renewal_id": self.request["id"],
                    "asked_for": self.request.get("chosen_plan"),
                    "renewal_date": self.request.get("renewal_date"),
                }
                if self.request
                else None
            ),
            "plan_in_reply": self.plan,
            "effective_date": self.effective_date,
            "action": self.action,
        }


def _same(a: str | None, b: str | None) -> bool:
    if not (a and b):
        return False
    return " ".join(a.casefold().split()) == " ".join(b.casefold().split())


def analyse_reply(
    facts: ReplyFacts, household: Household, ledger: Ledger, sender_domain: str | None
) -> ReplyAnalysis:
    findings: list[Finding] = []
    match = household.match(facts.supplier_name, facts.account_reference)
    account = match.account
    if account is None:
        findings.append(Finding("not_our_account", "error", match.problem or "no matching account"))
    elif match.problem and "is not our account" in match.problem:
        findings.append(Finding("account_match_uncertain", "error", match.problem))

    if account is not None and sender_domain is not None:
        allowed = {account.contact_email.rpartition("@")[2].lower(), *account.senders}
        if not any(sender_domain == d or sender_domain.endswith("." + d) for d in allowed if d):
            findings.append(
                Finding(
                    "sender_not_registered",
                    "error",
                    f"sent from {sender_domain}, not {account.display}'s registered address",
                )
            )

    request = None
    if account is not None:
        open_ = ledger.rows(
            "renewals", "account_key = ? AND status = 'switch_requested'", (account.key,)
        )
        request = max(open_, key=lambda r: r["created_at"]) if open_ else None

    when = parse_date(facts.effective_date)
    effective = when.isoformat() if when else None
    if any(f.severity == "error" for f in findings):
        action = "review"
    elif request is None:
        action = "file"
        findings.append(Finding("no_open_request", "info", "Hearth has no open request here"))
    elif facts.refuses_switch:
        action = "refused"
    elif facts.confirms_switch and (
        facts.plan_name is None or _same(facts.plan_name, request.get("chosen_plan"))
    ):
        action = "confirm"
    elif facts.confirms_switch:
        action = "review"
        findings.append(
            Finding(
                "plan_mismatch",
                "error",
                f"the reply confirms {facts.plan_name!r}, but Hearth asked for"
                f" {request.get('chosen_plan')!r}",
            )
        )
    else:
        action = "review"
        findings.append(Finding("reply_unclear", "warn", "the reply neither confirms nor refuses"))
    return ReplyAnalysis(account, match, request, facts.plan_name, effective, action, findings)
