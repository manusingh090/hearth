"""Call notes: what was really agreed, by whom, and when to chase it.

Hearth never records a claim as approved or paid from a call: only a written
confirmation can do that. Requests from people who are not verified participants
are reported and ignored.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from hearth.extract.schemas import CallFacts
from hearth.household import Account, AccountMatch, Household
from hearth.intake.transcript import Transcript
from hearth.validate.common import (
    Finding,
    add_working_days,
    money,
    parse_date,
    to_jsonable_money,
    working_days_in,
)


@dataclass
class CallAnalysis:
    account: Account | None
    match: AccountMatch
    call_date: date | None
    follow_up_date: date | None
    follow_up_basis: str
    claimed_amount: Decimal | None
    unverified_speakers: list[str]
    ignored_requests: int
    action: str
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_key": self.account.key if self.account else None,
            "call_date": self.call_date.isoformat() if self.call_date else None,
            "follow_up_date": self.follow_up_date.isoformat() if self.follow_up_date else None,
            "follow_up_basis": self.follow_up_basis,
            "claimed_amount": to_jsonable_money(self.claimed_amount),
            "claim_status_to_record": "pending",
            "unverified_speakers": self.unverified_speakers,
            "ignored_requests_from_unverified_speakers": self.ignored_requests,
            "action": self.action,
        }


def analyse_call(
    facts: CallFacts, household: Household, transcript: Transcript | None, today: date
) -> CallAnalysis:
    findings: list[Finding] = []
    match = household.match(facts.organisation, facts.policy_or_account_reference)
    account = match.account
    if account is None:
        findings.append(Finding("not_our_account", "warn", match.problem or "no matching account"))

    unverified = transcript.unverified_speakers() if transcript else []
    ignored = sum(1 for s in facts.statements if s.kind == "request" and s.speaker in unverified)
    if ignored:
        findings.append(
            Finding(
                "unverified_request_ignored",
                "warn",
                f"{ignored} request(s) from unverified speaker(s)"
                f" {', '.join(unverified)} were ignored",
            )
        )

    call_date = parse_date(facts.call_date)
    days = facts.follow_up_working_days or working_days_in(facts.promised_follow_up)
    start = call_date or today
    if days:
        follow_up = add_working_days(start, days)
        basis = f"{days} working days after {start.isoformat()} (bank holidays not counted)"
        if follow_up < today:
            findings.append(
                Finding(
                    "follow_up_overdue",
                    "warn",
                    f"the promised reply was due by {follow_up}; chase it now",
                )
            )
            follow_up = today
    else:
        follow_up = add_working_days(today, 5)
        basis = "no follow-up promised; defaulting to 5 working days from today"
        findings.append(Finding("no_follow_up_promised", "info", basis))

    if facts.outcome_stated_by_organisation and any(
        w in facts.outcome_stated_by_organisation.lower() for w in ("approved", "paid", "settled")
    ):
        findings.append(
            Finding(
                "outcome_needs_writing",
                "info",
                "an outcome was mentioned on the call; Hearth records the claim as"
                " pending until it is confirmed in writing",
            )
        )

    action = "log_claim" if account is not None and account.kind == "insurance" else "log_note"
    return CallAnalysis(
        account,
        match,
        call_date,
        follow_up,
        basis,
        money(facts.claimed_amount),
        unverified,
        ignored,
        action,
        findings,
    )
