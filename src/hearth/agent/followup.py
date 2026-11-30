"""Follow-ups: Hearth keeps working after the first document, with no human.

After every batch of documents, and every hour while the dashboard or `hearth watch`
runs (or on demand with `hearth tick`), code looks at what is still open and acts on
what is due:

- a bill whose payment shows up in an imported bank export is marked paid, and any
  approval still waiting to pay it is withdrawn, so it can never be paid twice. The
  payment must be exactly the bill's total, name the supplier in full and be dated from
  the end of the billing period to the due date; one bank line pays one bill. A payment
  that only might be the bill's goes to a person
- a bill due within 3 days with no payment seen is flagged; an overdue one escalated
- a claim past its follow-up date gets a chase email drafted to the insurer (sent
  only after approval) and a new follow-up date; after two chases, a person takes over
- a switch still unconfirmed a week before the renewal date is flagged
- an approval nobody decided on within 24 hours is asked for again, once

Each follow-up is a run of its own: a fixed playbook, executed by code through the
same executor and policy engine as everything else, with its own hash-chained trace
and a check in code afterwards. No model is needed, so follow-ups cost nothing and
behave the same in replay mode.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from hearth.agent.payments import carry_key, payment_key, settle
from hearth.agent.planner import substitute
from hearth.clock import parse_iso, utcnow
from hearth.household import Account
from hearth.ledger import payment_window
from hearth.runtime.events import Actor
from hearth.runtime.killswitch import Killed
from hearth.runtime.run import RunContext, RunStatus, Stage
from hearth.validate.bill import unsure_why
from hearth.validate.common import cash, money

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth, RunSummary

DUE_SOON_DAYS = 3
RENEWAL_WARNING_DAYS = 7
MAX_CHASES = 2
REASKED = "asked again: nobody decided within 24 hours"
REASKED_AFTER_KILL = "asked again: the kill switch voided the earlier request"


@dataclass
class FollowUp:
    key: str  # what has been done, so nothing is done twice
    kind: str
    title: str
    account: Account | None
    steps: list[dict[str, Any]]
    outcome: str  # done | awaiting_approval | needs_human
    check: dict[str, Any] = field(default_factory=dict)
    record: bool = True  # False: try this follow-up again next time

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key": self.key,
            "title": self.title,
            "account_key": self.account.key if self.account else None,
            "planned_steps": [s["tool"] for s in self.steps],
            "outcome": self.outcome,
        }


def _step(tool: str, step_id: str | None = None, **args: Any) -> dict[str, Any]:
    return {"id": step_id, "tool": tool, "args": args}


def _brief(section: str, severity: str, title: str, body: str) -> dict[str, Any]:
    return _step("brief_add", section=section, severity=severity, title=title, body=body)


def _finish(outcome: str, summary: str) -> dict[str, Any]:
    return _step("finish_run", outcome=outcome, summary=summary)


def _date(raw: str | None) -> date | None:
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _pounds(pence: int | None) -> str:
    return cash(money(pence / 100)) if pence is not None else "an unknown amount"


def _payee(hearth: Hearth, row: dict[str, Any]) -> str:
    account = hearth.household.get(row.get("account_key") or "")
    return account.display if account else (row.get("supplier") or "")


def _find(
    hearth: Hearth, bill: dict[str, Any], window: tuple[str, str] | None
) -> list[dict[str, Any]]:
    account = hearth.household.get(bill.get("account_key") or "")
    names = account.payee_names if account else (bill.get("supplier") or "",)
    return hearth.ledger.find_payment(
        bill["printed_total_pence"],
        names,
        window,
        bill_id=bill["id"],
        account_no=account.account if account else "",
    )


def _window(bill: dict[str, Any]) -> tuple[str, str] | None:
    def iso_or_none(raw: str | None) -> str | None:
        day = _date(raw)
        return day.isoformat() if day else None

    return payment_window(
        iso_or_none(bill.get("period_start")),
        iso_or_none(bill.get("period_end")),
        iso_or_none(bill.get("due_date")),
    )


def _txn(row: dict[str, Any]) -> tuple[Any, ...]:
    return (row["txn_id"], row["date"], row["amount_pence"])


def bank_payment(
    hearth: Hearth, bill: dict[str, Any], skip: set[tuple[Any, ...]] | None = None
) -> dict[str, Any] | None:
    """The bank debit that paid this bill: exactly its total, the payee named in full,
    dated from the end of the billing period to the due date, and not another bill's
    payment. A bill without those dates is never matched by code."""
    window = _window(bill)
    if bill.get("printed_total_pence") is None or not _payee(hearth, bill) or window is None:
        return None
    hits = [
        h
        for h in _find(hearth, bill, window)
        if h["match"] == "exact" and _txn(h) not in (skip or set())
    ]
    return hits[0] if hits else None


def bank_payment_maybe(
    hearth: Hearth, bill: dict[str, Any], skip: set[tuple[Any, ...]] | None = None
) -> dict[str, Any] | None:
    """A debit that might be this bill's payment but that code can't call it: the bill has
    no dates to tell, the debit came after the due date, or the bank line names the payee
    with something else ("Larkfield Mobile Insurance"). A person decides."""
    if bill.get("printed_total_pence") is None or not _payee(hearth, bill):
        return None
    window = _window(bill)
    for r in _find(hearth, bill, None):
        exact_in_window = (
            r["match"] == "exact"
            and window is not None
            and window[0] <= (r["date"] or "") <= window[1]
        )
        if _txn(r) in (skip or set()) or exact_in_window:
            continue
        if window is None or (r["date"] or "") >= window[0]:
            return r
    return None


def bank_refund(ledger: Any, claim: dict[str, Any]) -> dict[str, Any] | None:
    """The bank credit that is this refund: its exact amount, from the company, after the
    refund was logged."""
    if not claim.get("amount_pence"):
        return None
    words = [w for w in (claim.get("organisation") or "").split() if len(w) > 3]
    hits = ledger.find_credit(claim["amount_pence"], words, since=claim["created_at"][:10])
    return hits[0] if hits else None


def grocery_spend(hearth: Hearth, month: str) -> Decimal:
    """Money out to the household's grocery shops (or tagged food/groceries) this month."""
    stores = [s.casefold() for s in hearth.household.grocery_stores]
    total = 0
    for t in hearth.ledger.rows("transactions", "substr(date, 1, 7) = ?", (month,)):
        desc, cat = (t["description"] or "").casefold(), (t["category"] or "").casefold()
        if (t["amount_pence"] or 0) < 0 and (
            any(s in desc for s in stores) or cat in ("food", "groceries", "grocery")
        ):
            total += -t["amount_pence"]
    return Decimal(total) / 100


def _rule_ready(hearth: Hearth, bill: dict[str, Any], pending: list[Any], today: date) -> Any:
    """A payment waiting for a person that a standing rule now covers (the rule was made
    after the bill came, or the bank export with past payments arrived since)."""
    from hearth.agent.autopilot import consider

    for a in pending:
        if a.run_id == bill["run_id"] and a.tool == "bank_pay_bill":
            if consider(hearth, a, today).ok:
                return a
    return None


PAYMENT_SETTLE_MIN = 5  # a payment still unrecorded this long after its approval was used


def _payment_to_check(hearth: Hearth, bill: dict[str, Any], now: Any) -> Any:
    """An approved payment for this open bill that was used but never recorded: the run was
    cut off (a crash, a timeout) and only the bank knows whether it went through."""
    if hearth.real:
        return None  # real mode has no bank connection and never pays
    for a in hearth.services.approvals.list("used"):
        if a.tool != "bank_pay_bill" or not a.used_at:
            continue
        if parse_iso(a.used_at) > now - timedelta(minutes=PAYMENT_SETTLE_MIN):
            continue  # may still be in flight
        args = a.args
        if args.get("payee") == bill.get("account_key") and money(args.get("amount")) == money(
            (bill.get("printed_total_pence") or 0) / 100
        ):
            return a
    return None


def _still_wanted(hearth: Hearth, approval: Any) -> bool:
    """Is what this (voided) approval was for still waiting? Its run ended waiting on a
    person, not cut short (a killed or failed run's document is handled again from the
    start, and asks again itself), and the thing itself is still undone: the bill still
    open, the draft still unsent."""
    run = hearth.services.runs.get(approval.run_id)
    if run is None or run["status"] in ("running", "failed", "killed", "interrupted"):
        return False
    ledger = hearth.ledger
    if approval.tool == "outbox_send":
        draft = ledger.get("drafts", str(approval.args.get("draft_id") or ""))
        return draft is not None and draft["status"] == "draft"
    if approval.tool == "bank_pay_bill":
        return any(
            b["status"] == "due" for b in ledger.rows("bills", "run_id = ?", (approval.run_id,))
        )
    return bool(run["status"] in ("awaiting_approval", "needs_human"))


def _rule_pay_item(approval: Any, bill: dict[str, Any], name: str, account: Any) -> FollowUp:
    return FollowUp(
        f"rule_pay:{approval.id}",
        "rule_pay",
        f"Pay {name} under your standing rule",
        account,
        [_finish("done", f"{name} bill paid under a standing rule")],
        "done",
        {"approval_id": approval.id, "bill_id": bill["id"]},
    )


async def pay_now_under_rule(hearth: Hearth, approval_id: str) -> list[RunSummary]:
    """Right after a person makes a rule from a waiting bill: check it now, not at the next
    hourly follow-up. The same checks and the same run as the follow-up."""
    approval = hearth.services.approvals.get(approval_id)
    if approval.status != "pending" or approval.tool != "bank_pay_bill":
        return []
    for bill in hearth.ledger.rows("bills", "run_id = ? AND status = 'due'", (approval.run_id,)):
        if _rule_ready(hearth, bill, [approval], hearth.today()) is None:
            continue
        account = hearth.household.get(bill.get("account_key") or "")
        name = account.display if account else (bill.get("supplier") or "a supplier")
        return await run_follow_ups(hearth, items=[_rule_pay_item(approval, bill, name, account)])
    return []


def find_follow_ups(hearth: Hearth, today: date) -> list[FollowUp]:
    ledger, approvals = hearth.ledger, hearth.services.approvals
    done = ledger.follow_up_keys()
    pending = approvals.list("pending")
    now = utcnow()
    out: list[FollowUp] = []

    def add(item: FollowUp) -> None:
        if item.key not in done:
            out.append(item)

    # 1. bills: paid in the bank, due soon, overdue ------------------------------------------
    taken: set[tuple[Any, ...]] = set()  # bank lines given to a bill in this pass: once each
    for bill in ledger.rows("bills", "status = 'due'"):
        account = hearth.household.get(bill.get("account_key") or "")
        name = account.display if account else (bill.get("supplier") or "a supplier")
        amount = _pounds(bill.get("printed_total_pence"))
        paid = bank_payment(hearth, bill, taken)
        if paid is not None:
            taken.add(_txn(paid))
            add(
                FollowUp(
                    f"bill_paid:{bill['id']}",
                    "bill_paid",
                    f"{name} bill paid",
                    account,
                    [
                        _step("ledger_mark_bill_paid", bill_id=bill["id"]),
                        _brief(
                            "done",
                            "info",
                            f"{name} bill paid",
                            f"{amount} left the bank on {paid['date']}; Hearth marked the"
                            " bill paid.",
                        ),
                        _finish("done", f"{name} bill matched to a bank payment"),
                    ],
                    "done",
                    {"bill_id": bill["id"], "status": "paid"},
                )
            )
            continue
        maybe = bank_payment_maybe(hearth, bill, taken)
        if maybe is not None:
            add(
                FollowUp(
                    f"bill_paid_maybe:{bill['id']}:{maybe['txn_id']}",
                    "bill_paid_maybe",
                    f"{name} bill: paid?",
                    account,
                    [
                        _brief(
                            "action_needed",
                            "warn",
                            f"Was this the {name} payment?",
                            f"{amount} left the bank on {maybe['date']}, but Hearth can't tell"
                            " it is this bill's payment ("
                            + unsure_why(maybe, _window(bill), name)
                            + "). The bill stays open: if it was, mark it paid yourself.",
                        ),
                        _finish("needs_human", f"{name} bill may be paid: a person checks"),
                    ],
                    "needs_human",
                )
            )
        cut_off = _payment_to_check(hearth, bill, now)
        if cut_off is not None:
            add(
                FollowUp(
                    f"payment_check:{cut_off.id}",
                    "payment_check",
                    f"Check the {name} payment with the bank",
                    account,
                    [_finish("done", f"{name} payment checked with the bank")],
                    "done",
                    {"approval_id": cut_off.id, "bill_id": bill["id"]},
                )
            )
            continue
        ready = _rule_ready(hearth, bill, pending, today)
        if ready is not None:
            add(_rule_pay_item(ready, bill, name, account))
            continue
        due = _date(bill.get("due_date"))
        if due is None:
            continue
        waiting = any(a.run_id == bill["run_id"] and a.tool == "bank_pay_bill" for a in pending)
        days = (due - today).days
        if days < 0:
            add(
                FollowUp(
                    f"bill_overdue:{bill['id']}",
                    "bill_overdue",
                    f"{name} bill overdue",
                    account,
                    [
                        _brief(
                            "action_needed",
                            "high",
                            f"{name} bill is overdue",
                            f"{amount} was due on {due}, and "
                            + (
                                f"the only payment that might be it came on {maybe['date']}."
                                if maybe is not None
                                else "no payment has shown up in the bank exports Hearth has seen."
                            )
                            + (
                                " Your approval to pay it is still waiting in Hearth."
                                if waiting
                                else " Pay it, or tell Hearth if you already have."
                            ),
                        ),
                        _finish("needs_human", f"{name} bill overdue"),
                    ],
                    "needs_human",
                )
            )
        elif days <= DUE_SOON_DAYS:
            how = (
                "Your approval to pay it is waiting in Hearth."
                if waiting
                else "No payment has shown up in the bank yet."
            )
            add(
                FollowUp(
                    f"bill_due_soon:{bill['id']}",
                    "bill_due_soon",
                    f"{name} bill due in {days} day(s)",
                    account,
                    [
                        _brief(
                            "action_needed",
                            "warn",
                            f"{name} bill due {'today' if days == 0 else f'in {days} day(s)'}",
                            f"{amount} is due on {due}. {how}",
                        ),
                        _finish("done", f"{name} bill flagged as due soon"),
                    ],
                    "done",
                )
            )

    # 2. claims: chase the insurer, then hand over -------------------------------------------
    for claim in ledger.rows("claims", "status = 'pending'"):
        follow = _date(claim.get("follow_up_date"))
        account = hearth.household.get(claim.get("account_key") or "")
        if follow is None or follow > today or account is None:
            continue
        name = account.display
        chases = len([k for k in done if k.startswith(f"claim_chase:{claim['id']}:")])
        if chases >= MAX_CHASES:
            add(
                FollowUp(
                    f"claim_escalate:{claim['id']}",
                    "claim_escalate",
                    f"{name} claim: no answer",
                    account,
                    [
                        _brief(
                            "action_needed",
                            "high",
                            f"{name} has not answered about your claim",
                            f"Hearth chased {name} {chases} times about"
                            f' "{claim["subject"]}" and heard nothing. Please call them;'
                            " Hearth has stopped chasing.",
                        ),
                        _finish("needs_human", f"{name} claim needs a call"),
                    ],
                    "needs_human",
                )
            )
            continue
        who = hearth.household.members[0] if hearth.household.members else hearth.household.name
        amount = f" for {_pounds(claim['amount_pence'])}" if claim.get("amount_pence") else ""
        # Written as Hearth, never as a person, and from the ledger's own fields only:
        # nothing from the document (its subject could carry someone else's words).
        body = (
            "Hello,\n\n"
            f"I am Hearth, an AI agent that handles admin for {who}'s household, writing on"
            f" their behalf. On {claim['created_at'][:10]} they raised a claim{amount} on"
            f" account {account.account}, and were told to expect an update by {follow}."
            " Could you let us know where it stands, and whether you need anything else?\n\n"
            f"Thank you,\nHearth, for {who}"
        )
        add(
            FollowUp(
                f"claim_chase:{claim['id']}:{follow}",
                "claim_chase",
                f"Chase {name} about the claim",
                account,
                [
                    _step(
                        "outbox_draft_email",
                        "d",
                        subject=f"Claim update please: account {account.account}",
                        body=body,
                    ),
                    _step(
                        "request_send_approval",
                        draft_id="{{d.draft_id}}",
                        reason=f"no reply from {name} by {follow}",
                    ),
                    _step("ledger_reschedule_claim", "r", claim_id=claim["id"]),
                    _brief(
                        "action_needed",
                        "info",
                        f"Chase {name} about your claim?",
                        f"No update by {follow}. Hearth drafted a polite chase to"
                        f" {account.contact_email}; approve it to send. Next check:"
                        " {{r.follow_up_date}}.",
                    ),
                    _finish("awaiting_approval", f"chase drafted to {name}"),
                ],
                "awaiting_approval",
                {"claim_id": claim["id"]},
            )
        )

    # 2b. travel refunds: received (the bank shows it) or overdue -----------------------------
    for claim in ledger.rows("claims", "status = 'pending' AND account_key IS NULL"):
        if not claim.get("amount_pence"):
            continue
        who = claim.get("organisation") or "the company"
        amount = _pounds(claim["amount_pence"])
        paid = bank_refund(ledger, claim)
        if paid is not None:
            add(
                FollowUp(
                    f"refund_received:{claim['id']}",
                    "refund_received",
                    f"Refund from {who} received",
                    None,
                    [
                        _step("ledger_mark_refund_received", claim_id=claim["id"]),
                        _brief(
                            "done",
                            "info",
                            f"Refund from {who} received",
                            f"{amount} arrived on {paid['date']}.",
                        ),
                        _finish("done", f"refund from {who} received"),
                    ],
                    "done",
                )
            )
            continue
        due = _date(claim.get("follow_up_date"))
        if due is not None and due < today:
            add(
                FollowUp(
                    f"refund_overdue:{claim['id']}",
                    "refund_overdue",
                    f"Refund from {who} overdue",
                    None,
                    [
                        _brief(
                            "action_needed",
                            "warn",
                            f"Refund from {who} is late",
                            f"{amount} for {claim.get('reference') or 'the cancelled booking'}"
                            f" was due by {due} and has not shown up in the bank exports. Chase"
                            f" {who}, or tell Hearth if it arrived another way.",
                        ),
                        _finish("needs_human", f"refund from {who} overdue"),
                    ],
                    "needs_human",
                )
            )

    # 2c. groceries: spending against the monthly budget ---------------------------------------
    budget = hearth.household.grocery_budget
    if budget:
        month = today.strftime("%Y-%m")
        spent = grocery_spend(hearth, month)
        share = spent / Decimal(str(budget))
        for level, section, sev in (
            (Decimal("1"), "action_needed", "warn"),
            (Decimal("0.8"), "watch", "info"),
        ):
            if share >= level:
                add(
                    FollowUp(
                        f"grocery_budget:{month}:{int(level * 100)}",
                        "grocery_budget",
                        f"Groceries at {int(share * 100)}% of budget",
                        None,
                        [
                            _brief(
                                section,
                                sev,
                                f"Groceries: {int(share * 100)}% of this month's budget",
                                f"{_pounds(int(spent * 100))} spent on groceries in {month}"
                                f" (budget {_pounds(int(Decimal(str(budget)) * 100))}), from the"
                                " bank exports Hearth has seen.",
                            ),
                            _finish("done", "grocery budget checked"),
                        ],
                        "done",
                    )
                )
                break

    # 3. switches not confirmed close to the renewal date ------------------------------------
    for renewal in ledger.rows("renewals", "status = 'switch_requested'"):
        when = _date(renewal.get("renewal_date"))
        if when is None or (when - today).days > RENEWAL_WARNING_DAYS:
            continue
        account = hearth.household.get(renewal.get("account_key") or "")
        name = account.display if account else (renewal.get("supplier") or "the supplier")
        asked = [a for a in pending if a.run_id == renewal["run_id"]]
        days = (when - today).days
        how = (
            "Your approval is still waiting in Hearth; without it nothing changes."
            if asked
            else f"Check that {name} confirmed the move to {renewal.get('chosen_plan')}."
        )
        add(
            FollowUp(
                f"renewal_check:{renewal['id']}",
                "renewal_check",
                f"{name} renewal: switch not confirmed",
                account,
                [
                    _brief(
                        "action_needed",
                        "warn",
                        f"{name} renews {'today' if days == 0 else f'in {days} day(s)'}"
                        if days >= 0
                        else f"{name} renewed on {when}",
                        f"The switch to {renewal.get('chosen_plan')} is not confirmed yet. {how}",
                    ),
                    _finish("needs_human", f"{name} switch not confirmed"),
                ],
                "needs_human",
            )
        )

    # 4. approvals nobody decided on ----------------------------------------------------------
    for approval in pending:
        if parse_iso(approval.expires_at) > now:
            continue
        if approval.why == REASKED:
            add(
                FollowUp(
                    f"approval_dropped:{approval.id}",
                    "approval_dropped",
                    "Approval lapsed twice",
                    None,
                    [
                        _step("approvals_lapse", approval_id=approval.id),
                        _brief(
                            "watch",
                            "warn",
                            "Hearth stopped asking",
                            f"Nobody decided on this twice, so it was dropped: {approval.display}",
                        ),
                        _finish("done", "lapsed approval dropped"),
                    ],
                    "done",
                )
            )
        else:
            add(
                FollowUp(
                    f"approval_reask:{approval.id}",
                    "approval_reask",
                    "Asked again for an approval",
                    None,
                    [
                        _step("approvals_reask", approval_id=approval.id),
                        _brief(
                            "action_needed",
                            "warn",
                            "Still waiting for your decision",
                            f"Nobody decided within 24 hours, so Hearth asked again:"
                            f" {approval.display}",
                        ),
                        _finish("awaiting_approval", "approval asked for again"),
                    ],
                    "awaiting_approval",
                )
            )

    # 4b. approvals the kill switch voided, for documents still waiting on them: otherwise
    # the run says "waiting for approval" while there is nothing left to approve.
    live = {a.digest for a in approvals.list() if a.status in ("pending", "approved", "used")}
    for approval in approvals.list("void"):
        if not (approval.decided_by or "").startswith("kill switch") or approval.digest in live:
            continue
        if not _still_wanted(hearth, approval):
            continue
        live.add(approval.digest)
        add(
            FollowUp(
                f"approval_after_kill:{approval.id}",
                "approval_after_kill",
                "Asked again after the kill switch",
                None,
                [
                    _step("approvals_reask", approval_id=approval.id),
                    _brief(
                        "action_needed",
                        "warn",
                        "Asked again after the kill switch",
                        "The kill switch voided this request and nothing was done. It is"
                        f" waiting for your decision again: {approval.display}",
                    ),
                    _finish("awaiting_approval", "approval asked for again after the kill"),
                ],
                "awaiting_approval",
            )
        )

    # 5. the weekly digest, on Sundays (real and trial mode; `hearth digest` shows it anywhere)
    if today.weekday() == 6 and hearth.digest_enabled:
        from hearth.agent.digest import week_key

        week = week_key(today)
        add(
            FollowUp(
                f"digest:{week}",
                "weekly_digest",
                f"Weekly digest {week}",
                None,
                [
                    _step("digest_send"),
                    _brief(
                        "done",
                        "info",
                        f"Weekly digest {week}",
                        "Hearth wrote this week's digest"
                        + (
                            " and emailed it to you."
                            if hearth.mailer
                            else f" (out/digest-{week}.md)."
                        ),
                    ),
                    _finish("done", f"weekly digest {week}"),
                ],
                "done",
            )
        )
    return out


def _verify(hearth: Hearth, item: FollowUp, ctx: RunContext, results: list[Any]) -> list[str]:
    """Read the ledger and approvals back; the playbook's word is not proof."""
    problems = [f"{r.code}: {r.error}" for r in results if not r.ok]
    records = hearth.ledger.for_run(ctx.run_id)
    if not records["brief_items"]:
        problems.append("no brief item written")
    if item.kind == "bill_paid":
        bill = hearth.ledger.get("bills", item.check["bill_id"])
        if not bill or bill["status"] != "paid":
            problems.append("bill not marked paid")
    if item.kind == "rule_pay" and item.outcome == "done":
        bill = hearth.ledger.get("bills", item.check["bill_id"])
        if not bill or bill["status"] != "paid":
            problems.append("bill not marked paid")
    if item.kind == "claim_chase":
        to = item.account.contact_email if item.account else None
        if not records["drafts"] or any(d["to_addr"] != to for d in records["drafts"]):
            problems.append("no chase drafted to the registered address")
        pending = [a for a in hearth.services.approvals.list("pending") if a.run_id == ctx.run_id]
        if not any(a.tool == "outbox_send" for a in pending):
            problems.append("no approval requested to send the chase")
    return problems


async def run_follow_ups(
    hearth: Hearth, today: date | None = None, items: list[FollowUp] | None = None
) -> list[RunSummary]:
    from hearth.agent.runner import RunSummary

    today = today or hearth.today()
    summaries: list[RunSummary] = []
    for item in items if items is not None else find_follow_ups(hearth, today):
        if hearth.services.kill.engaged():
            break
        started = utcnow()
        scope = {s["tool"] for s in item.steps} | {"brief_add", "finish_run"}
        if item.kind == "payment_check":
            scope.add("bank_find_payment")
        label = item.title.replace("/", "-")
        ctx = hearth.services.start_run(
            scope=scope, doc_path=f"follow-up: {label}", kind="follow_up"
        )
        ctx.artifacts.update(
            analysis=item,
            doc={"path": label},
            today=today,
            intro=f"Hearth followed up on its own: {item.title}.",
        )
        ctx.emit("follow_up_started", Actor.CODE, today=today.isoformat(), **item.to_dict())
        status, reason = RunStatus.FAILED, "follow-up did not finish"
        try:
            ctx.set_stage(Stage.PLAN)
            if item.kind == "payment_check":
                await _check_payment(hearth, ctx, item)
            if item.kind == "rule_pay":
                approval = hearth.services.approvals.get(item.check["approval_id"])
                if not await hearth._pay_under_rules(ctx, [approval]):
                    item.outcome = "needs_human"
                    item.steps = [
                        _brief(
                            "action_needed",
                            "warn",
                            f"Check: {item.title}",
                            "Hearth could not pay it under the rule; your approval is"
                            " still needed. The run's trace says why.",
                        ),
                        _finish("needs_human", "could not pay under the standing rule"),
                    ]
            outputs: dict[str, Any] = {}
            results = []
            for step in item.steps:
                args = substitute(step["args"], outputs)
                result = await hearth.services.executor.call(ctx, step["tool"], args)
                results.append(result)
                if not result.ok:
                    break
                if step["id"]:
                    outputs[step["id"]] = result.data
            ctx.set_stage(Stage.VERIFY)
            problems = _verify(hearth, item, ctx, results)
            ctx.emit(
                "verify_finished",
                Actor.CODE,
                ok=not problems,
                checks=[
                    {
                        "check": "follow-up done as planned",
                        "ok": not problems,
                        "detail": "; ".join(problems),
                    }
                ],
            )
            ctx.set_stage(Stage.REPORT)
            if problems:
                hearth.ledger.add_brief_item(
                    ctx.run_id,
                    "action_needed",
                    "warn",
                    f"Check: {item.title}",
                    "Hearth's follow-up did not complete: " + "; ".join(problems),
                )
                status, reason = RunStatus.NEEDS_HUMAN, "; ".join(problems)
            else:
                status = {
                    "done": RunStatus.DONE,
                    "awaiting_approval": RunStatus.AWAITING_APPROVAL,
                    "needs_human": RunStatus.NEEDS_HUMAN,
                }[item.outcome]
                reason = item.title
            await hearth.notify(ctx)
        except Killed as exc:
            ctx.emit("run_killed", reason=str(exc))
            ctx.finish(RunStatus.KILLED, f"stopped by the kill switch: {exc}")
            break
        except Exception as exc:  # a bug: record it and carry on with the next item
            import traceback

            ctx.emit(
                "run_crashed",
                error=f"{type(exc).__name__}: {exc}",
                traceback=traceback.format_exc()[-4000:],
            )
            status, reason = RunStatus.FAILED, f"internal error: {type(exc).__name__}: {exc}"
        ctx.finish(status, reason)
        if item.record:
            hearth.ledger.record_follow_up(item.key, item.kind, ctx.run_id)
        seconds = (utcnow() - started).total_seconds()
        summaries.append(
            RunSummary(ctx.run_id, label, "follow_up", str(status), reason, 0.0, round(seconds, 2))
        )
    if summaries:
        hearth.ledger.write_brief_markdown(hearth.household.name)
    return summaries


async def _check_payment(hearth: Hearth, ctx: RunContext, item: FollowUp) -> None:
    """Ask the bank about a cut-off payment by its key (the approval's id). Paid: record it
    and withdraw any request to pay it again. Not paid: ask the household again, once.
    The bank can't be reached: say so and try again at the next follow-up."""
    svc = hearth.services
    used = svc.approvals.get(item.check["approval_id"])
    title = item.title.replace("Check the ", "").replace(" payment with the bank", "")
    key = payment_key(svc.conn, used)
    found = await svc.executor.call(ctx, "bank_find_payment", {"key": key})
    again = [
        a for a in svc.approvals.list("pending") if a.tool == used.tool and a.args == used.args
    ]
    if not found.ok:
        item.record = False
        item.outcome = "needs_human"
        item.steps = [
            _brief(
                "watch",
                "info",
                f"Couldn't check {title} payment yet",
                "A payment was cut off and the bank could not be reached to check it."
                " Hearth asks again at the next follow-up; nothing is paid meanwhile.",
            ),
            _finish("needs_human", "bank not reachable; will check again"),
        ]
    elif found.data.get("found"):
        settle(hearth, ctx.run_id, used.tool, used.args, utcnow())
        for a in again:
            svc.approvals.lapse(a.id, by="code:payment-check")
        paid = found.data["payment"]
        item.steps = [
            _brief(
                "done",
                "info",
                f"{title} payment confirmed by the bank",
                f"The payment was cut off before Hearth recorded it, but the bank took it"
                f" ({paid.get('payment_id')}, {paid.get('amount')}). Bill marked paid"
                + ("; the request to pay it again was withdrawn." if again else "."),
            ),
            _finish("done", "payment confirmed by the bank"),
        ]
    elif again:
        item.outcome = "awaiting_approval"
        item.steps = [
            _brief(
                "action_needed",
                "warn",
                f"{title} payment did not go through",
                "The bank confirms it never took the payment that was cut off. Your"
                " request to pay it again is waiting on the dashboard.",
            ),
            _finish("awaiting_approval", "not paid; approval to retry is waiting"),
        ]
    else:
        new = svc.approvals.request(
            ctx.run_id,
            used.tool,
            used.args,
            "the payment was cut off and the bank confirms it was not made; approve again to pay",
            used.display,
        )
        carry_key(svc.conn, new.id, key)
        ctx.emit(
            "approval_requested",
            Actor.POLICY,
            approval_id=new.id,
            tool=used.tool,
            display=used.display,
            replaces=used.id,
        )
        item.outcome = "awaiting_approval"
        item.steps = [
            _brief(
                "action_needed",
                "warn",
                f"{title} payment did not go through",
                "It was cut off, and the bank confirms it never took it. Approve it again"
                " on the dashboard to pay; nothing is paid until you do.",
            ),
            _finish("awaiting_approval", "not paid; asked again"),
        ]
