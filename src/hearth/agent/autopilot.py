"""Autopilot: finish a routine bill with no person involved, under a standing rule.

After a run asks to pay a bill, code (never the model) decides whether a standing
rule covers it. Every check below must pass; one failure and the approval waits for a
person, exactly as without rules:

1. the action's autonomy level allows rules (config/autonomy.toml, L2 or lower);
2. an active, unexpired rule with a valid signature covers this payee;
3. the document passed the provenance gate (policy/provenance.py), and an email's
   origin was vouched for by the household's own mail server (its checked
   Authentication-Results): in the sandbox an email is only a file, so a rule never
   pays from one there;
4. the payment matches an open bill in the ledger: same payee, amount and reference;
5. the amount is at most the rule's maximum;
6. it is within the rule's percentage of the average of the last three payments to
   this payee in the bank exports (no history: a person decides);
7. it is due between today and 45 days from now, and it is not paid already: not in
   the bank exports, and not by Hearth (a payment a person or a rule approved);
8. once a billing cycle: no payment by Hearth to this payee in the last 25 days,
   whoever approved it;
9. the spending limits for automatic payments are not reached. Reaching one suspends
   every rule and tells the household.

If all pass, the pending approval is approved "by standing rule R" and run through
the same path a person's approval takes (agent/actions.py): policy engine, hard caps,
kill switch, audit trail.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from hearth.agent.payments import open_bill
from hearth.clock import iso, utcnow
from hearth.ledger import names_payee
from hearth.policy.approvals import Approval
from hearth.policy.provenance import Provenance
from hearth.runtime.events import Actor
from hearth.validate.bill import overlap_days, overlapping_bills, same_bill_dates
from hearth.validate.common import parse_date

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth
    from hearth.runtime.run import RunContext

DUE_WITHIN_DAYS = 45
HISTORY_DAYS = 100
CYCLE_DAYS = 25


SCHEMA = """
CREATE TABLE IF NOT EXISTS provenance (
    run_id TEXT PRIMARY KEY, ok INTEGER NOT NULL, source TEXT, reasons TEXT
);
"""


def payments_by_hearth(
    hearth: Hearth, payee: str, since: datetime | None = None
) -> list[dict[str, Any]]:
    """Every bill payment Hearth made to this payee, whoever approved it (a person, a
    rule): from the approvals that were used, oldest first."""
    out = []
    for a in hearth.services.approvals.list("used"):
        if a.tool != "bank_pay_bill" or str(a.args.get("payee")) != payee or not a.used_at:
            continue
        if since is not None and a.used_at < iso(since):
            continue
        out.append(
            {
                "at": a.used_at,
                "by": a.decided_by or "unknown",
                "amount_pence": int(Decimal(str(a.args.get("amount", "0"))) * 100),
                "reference": str(a.args.get("reference") or ""),
            }
        )
    return sorted(out, key=lambda p: p["at"])


def paid_by_hearth(hearth: Hearth, bill: dict[str, Any]) -> dict[str, Any] | None:
    """This same bill, already paid by Hearth (whoever approved it): another record of it
    in the ledger marked paid, with the same supplier and bill reference, or the same
    amount and billing period (or due date) whatever its reference (a bill first recorded
    with no reference, then again with one); or a used payment with its reference."""
    key = bill.get("account_key")
    if not key:
        return None
    ref = (bill.get("bill_reference") or "").strip()
    dates = (
        parse_date(bill.get("period_start")),
        parse_date(bill.get("period_end")),
        parse_date(bill.get("due_date")),
    )
    for row in hearth.ledger.rows("bills", "account_key = ? AND status = 'paid'", (key,)):
        if row["id"] == bill.get("id"):
            continue
        if ref and (row.get("bill_reference") or "").strip() == ref:
            same = True
        else:
            # The same amount with nearly the same dates (a reissue may move them a day)
            same = row.get("printed_total_pence") == bill.get(
                "printed_total_pence"
            ) and same_bill_dates(row, *dates)
        if same:
            return {"at": row.get("updated_at") or "", "by": "ledger"}
    if ref:
        for p in payments_by_hearth(hearth, key):
            if p["reference"] == ref and p["amount_pence"] == bill.get("printed_total_pence"):
                return p
    return None


@dataclass
class RuleCheck:
    ok: bool
    rule_id: str | None
    checks: list[dict[str, Any]] = field(default_factory=list)

    def add(self, name: str, ok: bool, failed: str = "", passed: str = "") -> bool:
        """Record a check with a sentence that is true for its result: `passed` when it
        passed, `failed` when it did not."""
        self.checks.append({"check": name, "ok": ok, "detail": passed if ok else failed})
        return ok

    @property
    def failed(self) -> list[str]:
        return [f"{c['check']}: {c['detail']}" for c in self.checks if not c["ok"]]


def save_provenance(hearth: Hearth, run_id: str, p: Provenance) -> None:
    conn = hearth.services.conn
    conn.executescript(SCHEMA)
    conn.execute(
        "INSERT OR REPLACE INTO provenance (run_id, ok, source, reasons) VALUES (?, ?, ?, ?)",
        (
            run_id,
            int(p.ok),
            "email (authenticated)" if p.authenticated else p.source,
            "; ".join(p.reasons),
        ),
    )


def _provenance(hearth: Hearth, run_id: str) -> tuple[bool, str]:
    conn = hearth.services.conn
    conn.executescript(SCHEMA)
    row = conn.execute(
        "SELECT ok, source, reasons FROM provenance WHERE run_id = ?", (run_id,)
    ).fetchone()
    if row is None:
        return False, "not checked for this document"
    if row[0] and row[1] == "email":
        return False, (
            "an email your own mail server did not vouch for (no checked"
            " Authentication-Results): a rule never pays from one"
        )
    return bool(row[0]), row[2] or ""


def past_payments(hearth: Hearth, payee: str, before: date) -> list[Decimal]:
    """The last three bank debits to this payee (its full name in the description)."""
    account = hearth.household.get(payee)
    if account is None:
        return []
    since = (before - timedelta(days=HISTORY_DAYS)).isoformat()
    rows = [
        r
        for r in hearth.ledger.rows("transactions", "amount_pence < 0 AND date >= ?", (since,))
        if names_payee(r["description"], account.payee_names, account.account)
        and (r["date"] or "") <= before.isoformat()
    ]
    rows.sort(key=lambda r: r["date"] or "")
    return [Decimal(-r["amount_pence"]) / 100 for r in rows[-3:]]


def paid_bills(hearth: Hearth, payee: str, not_run: str) -> list[Decimal]:
    """The last three bills to this payee that were paid (with your approval or a rule's)."""
    rows = hearth.ledger.rows(
        "bills",
        "status = 'paid' AND account_key = ? AND run_id != ? AND printed_total_pence > 0",
        (payee, not_run),
    )
    rows.sort(key=lambda r: r["due_date"] or "")
    return [Decimal(r["printed_total_pence"]) / 100 for r in rows[-3:]]


SUGGEST_AFTER = 2  # bills from one payee approved by a person, as they were


def suggested_max(amounts: list[Decimal], cap: Decimal) -> Decimal:
    """Room for normal ups and downs: half as much again as the largest, rounded up to 5."""
    from decimal import ROUND_CEILING

    most = (max(amounts) * Decimal("1.5") / 5).to_integral_value(ROUND_CEILING) * 5
    return min(most, cap)


def rule_suggestions(hearth: Hearth) -> list[dict[str, Any]]:
    """Payees whose bills a person approved, unchanged, at least twice, and that have no
    rule yet: Hearth offers a standing rule. It only offers; a person makes it."""
    paid: dict[str, list[Decimal]] = {}
    for a in hearth.services.approvals.list("used"):
        if a.tool == "bank_pay_bill" and (a.decided_by or "").startswith("human"):
            paid.setdefault(str(a.args.get("payee")), []).append(Decimal(str(a.args["amount"])))
    ruled = {r.payee for r in hearth.rules.list() if r.status in ("active", "suspended")}
    dismissed = hearth.ledger.follow_up_keys()
    out = []
    for payee, amounts in paid.items():
        account = hearth.household.get(payee)
        if (
            len(amounts) < SUGGEST_AFTER
            or payee in ruled
            or f"rule_suggestion_dismissed:{payee}" in dismissed
            or account is None
        ):
            continue
        most = suggested_max(amounts, hearth.services.limits.max_single_payment)
        out.append(
            {
                "payee": payee,
                "display": account.display,
                "times": len(amounts),
                "amounts": [f"{x:.2f}" for x in amounts],
                "max": f"{most:.2f}",
                "basis": f"{amounts[-1]:.2f}",
            }
        )
    return out


def consider(hearth: Hearth, approval: Approval, today: date) -> RuleCheck:
    from hearth.agent.followup import bank_payment

    svc = hearth.services
    tool, args = approval.tool, approval.args
    payee = str(args.get("payee", ""))
    result = RuleCheck(False, None)
    if not result.add(
        "autonomy level",
        svc.autonomy is not None and svc.autonomy.allows_rules(tool),
        f"{tool} is {svc.autonomy.level(tool) if svc.autonomy else 'L3'}: always asks",
        f"{tool} is {svc.autonomy.level(tool) if svc.autonomy else 'L3'}: a rule may approve it",
    ):
        return result
    rule, why = hearth.rules.usable(tool, payee)
    if not result.add(
        "standing rule",
        rule is not None,
        why,
        f"{rule.id}: active, signed, until {rule.expires_at[:10]}" if rule else "",
    ):
        return result
    assert rule is not None
    result.rule_id = rule.id
    ok, why = _provenance(hearth, approval.run_id)
    result.add("provenance", ok, why, "from the registered sender, with nothing hidden or injected")

    amount = Decimal(str(args.get("amount", "0")))
    pence = int((amount * 100).to_integral_value())
    bill = open_bill(hearth.ledger, args)
    result.add(
        "matches an open bill",
        bill is not None and (bill["bill_reference"] or "") in (str(args.get("reference", "")), ""),
        "no open bill in the ledger with this payee, amount and reference",
        f"the open bill {bill['bill_reference'] or ''} for {amount}".replace("  ", " ")
        if bill
        else "",
    )
    result.add(
        "under the rule's maximum",
        pence <= rule.max_pence,
        f"{amount} is over the rule's {rule.max_pence / 100:.2f}",
        f"{amount} is within the rule's {rule.max_pence / 100:.2f}",
    )
    history, source = past_payments(hearth, payee, today), "bank payments"
    if not history:
        history, source = paid_bills(hearth, payee, approval.run_id), "bills you paid"
    if not history and rule.basis_pence:
        history, source = [Decimal(rule.basis_pence) / 100], "the bill you made the rule from"
    if history:
        usual = sum(history, Decimal("0")) / len(history)
        off = abs(amount - usual) / usual * 100 if usual else Decimal("100")
        result.add(
            "close to the usual amount",
            off <= rule.within_pct,
            f"{amount} is {off:.0f}% from the usual {usual:.2f}, from {source}"
            f" (rule allows {rule.within_pct}%)",
            f"{amount} is {off:.0f}% from the usual {usual:.2f}, from {source}"
            f" (rule allows {rule.within_pct}%)",
        )
    else:
        result.add("close to the usual amount", False, "no past payments to compare with")
    if bill is not None:
        due = date.fromisoformat(bill["due_date"]) if bill["due_date"] else None
        result.add(
            "due soon, not overdue",
            due is not None and today <= due <= today + timedelta(days=DUE_WITHIN_DAYS),
            f"due date {due or 'unknown'}: outside today to {DUE_WITHIN_DAYS} days ahead",
            f"due {due}",
        )
        in_bank, by_hearth = bank_payment(hearth, bill), paid_by_hearth(hearth, bill)
        result.add(
            "not already paid",
            in_bank is None and by_hearth is None,
            "the bank already shows this payment"
            if in_bank is not None
            else f"Hearth already paid this bill on {(by_hearth or {}).get('at', '')[:10]}",
            "no payment for it in the bank exports or by Hearth",
        )
        start, end = parse_date(bill.get("period_start")), parse_date(bill.get("period_end"))
        others = [
            r
            for r in hearth.ledger.rows("bills", "account_key = ?", (bill["account_key"],))
            if r["id"] != bill["id"]
        ]
        overlap = overlapping_bills(others, start, end)
        result.add(
            "no other bill for the same days",
            not overlap,
            f"another bill ({overlap[0].get('period_start')} to"
            f" {overlap[0].get('period_end')}) covers {overlap_days(overlap[0], start, end)}"
            " of the same days"
            if overlap
            else "",
            "no other bill covers these days"
            if start and end
            else "the bill gives no billing period (the same bill is found by its due date)",
        )
    if rule.once_per_cycle:
        recent = payments_by_hearth(hearth, payee, utcnow() - timedelta(days=CYCLE_DAYS))
        result.add(
            "once a billing cycle",
            not recent,
            f"Hearth already paid {payee} on {recent[-1]['at'][:10]} ({recent[-1]['by']})"
            if recent
            else "",
            f"no payment by Hearth to {payee} in the last {CYCLE_DAYS} days",
        )
    limit_hit = spending_limit_hit(hearth, payee, amount)
    result.add(
        "spending limits",
        limit_hit is None,
        limit_hit or "",
        "within the limits for automatic payments (day, week, month, payee)",
    )
    result.ok = all(c["ok"] for c in result.checks)
    return result


def spending_limit_hit(hearth: Hearth, payee: str, amount: Decimal) -> str | None:
    rules, now = hearth.rules, utcnow()
    lim = rules.limits
    for label, since, cap, who in (
        ("today", now - timedelta(days=1), lim.daily, None),
        ("this week", now - timedelta(days=7), lim.weekly, None),
        ("this month", now - timedelta(days=30), lim.monthly, None),
        ("to this payee this month", now - timedelta(days=30), lim.per_payee_month, payee),
    ):
        spent = rules.spent(since, who)
        if spent + amount > cap:
            return f"automatic payments {label} would reach {spent + amount:.2f}, over {cap:.2f}"
    return None


async def apply_rules(hearth: Hearth, ctx: RunContext, approvals: list[Approval]) -> list[str]:
    """Approve, by rule, the pending approvals a standing rule covers. Returns their ids;
    the caller runs them through agent/actions.execute_approval."""
    approved = []
    today = hearth.today()
    for approval in approvals:
        if approval.status != "pending" or approval.tool not in ("bank_pay_bill",):
            continue
        check = consider(hearth, approval, today)
        ctx.emit(
            "rule_checked",
            Actor.CODE,
            approval_id=approval.id,
            rule_id=check.rule_id,
            ok=check.ok,
            checks=check.checks,
        )
        if not check.ok:
            if check.rule_id and any(
                c["check"] == "spending limits" and not c["ok"] for c in check.checks
            ):
                suspended = hearth.rules.suspend_all("auto:spending_limit")
                from hearth.agent.alerts import raise_alert

                raise_alert(
                    hearth,
                    f"rules_paused:{ctx.run_id}",
                    "Hearth paused your standing rules",
                    "; ".join(check.failed)
                    + f". {len(suspended)} rule(s) are paused until you turn them back on"
                    " (dashboard, Safety & audit). The payment waits for your approval.",
                )
                hearth.ledger.add_brief_item(
                    ctx.run_id,
                    "action_needed",
                    "warn",
                    "Standing rules paused: spending limit reached",
                    "; ".join(check.failed)
                    + f". {len(suspended)} rule(s) are paused until you turn them back on;"
                    " this payment waits for you.",
                )
            elif check.rule_id:
                hearth.ledger.add_brief_item(
                    ctx.run_id,
                    "watch",
                    "info",
                    "Your standing rule did not cover this one",
                    "Hearth asks you instead because: " + "; ".join(check.failed) + ".",
                )
            continue
        rule = hearth.rules.get(check.rule_id or "")
        hearth.services.approvals.approve(approval.id, by=f"rule:{rule.id}")
        pence = int((Decimal(str(approval.args["amount"])) * 100).to_integral_value())
        hearth.rules.record_use(rule, approval.id, ctx.run_id, pence)
        ctx.emit(
            "approved_by_rule",
            Actor.POLICY,
            approval_id=approval.id,
            rule_id=rule.id,
            rule=rule.describe(),
        )
        approved.append(approval.id)
    return approved
