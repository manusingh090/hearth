"""The weekly digest: one short email on Sunday about the household's admin.

Written by code from the ledger, never by the model: what was paid and handled this
week, what is waiting for you, what is coming up in the next two weeks, and the money
(savings, refunds, the grocery budget). Real and trial mode email it to the household's
own address; the sandbox saves it to out/digest-<week>.md.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

from hearth.validate.common import cash, money

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth


def week_key(today: date) -> str:
    year, week, _ = today.isocalendar()
    return f"{year}-W{week:02d}"


def _pounds(pence: int | None) -> str:
    return cash(money((pence or 0) / 100))


def compose(hearth: Hearth, today: date) -> tuple[str, str]:
    from hearth.agent.followup import grocery_spend

    ledger, svc = hearth.ledger, hearth.services
    since = (today - timedelta(days=7)).isoformat()
    soon = (today + timedelta(days=14)).isoformat()
    lines: list[str] = []

    runs = svc.conn.execute(
        "SELECT status FROM runs WHERE started_at >= ? AND kind != 'approved_action'", (since,)
    ).fetchall()
    on_own = sum(1 for (s,) in runs if s == "done")
    lines.append(
        f"This week Hearth handled {len(runs)} item(s); {on_own} were finished with nothing"
        " needed from you."
    )

    paid = ledger.rows("bills", "status = 'paid' AND updated_at >= ?", (since,))
    if paid:
        lines += ["", "Paid"]
        lines += [
            f"* {b['supplier'] or b['account_key']}: {_pounds(b['printed_total_pence'])}"
            for b in paid
        ]

    pending = svc.approvals.list("pending")
    questions = hearth.questions.pending()
    todo = [b for b in ledger.brief() if b["section"] == "action_needed"]
    if pending or questions or todo:
        lines += ["", "Waiting for you"]
        lines += [f"* Approve or deny: {a.display}" for a in pending]
        lines += [f"* Question: {q['prompt']}" for q in questions]
        lines += [f"* {b['title']}" for b in todo[-5:]]

    due = ledger.rows(
        "bills", "status = 'due' AND due_date BETWEEN ? AND ?", (today.isoformat(), soon)
    )
    reminders = ledger.rows("reminders", "due_date BETWEEN ? AND ?", (today.isoformat(), soon))
    trips = ledger.rows(
        "trips", "status != 'cancelled' AND start_date BETWEEN ? AND ?", (today.isoformat(), soon)
    )
    if due or reminders or trips:
        lines += ["", "Coming up (next two weeks)"]
        for b in due:
            who = b["supplier"] or b["account_key"]
            lines.append(f"* {b['due_date']}: {who} bill, {_pounds(b['printed_total_pence'])}")
        lines += [f"* {r['due_date']}: {r['title']}" for r in reminders]
        lines += [f"* {t['start_date']}: trip with {t['provider']}" for t in trips]

    money_lines = []
    saved = ledger.rows("renewals", "saving_pence > 0 AND updated_at >= ?", (since,))
    for r in saved:
        money_lines.append(
            f"* {r['supplier']}: {_pounds(r['saving_pence'])} a year cheaper ({r['status']})"
        )
    for c in ledger.rows("claims", "status = 'pending' AND amount_pence > 0"):
        money_lines.append(
            f"* Refund waiting: {_pounds(c['amount_pence'])} from {c['organisation']},"
            f" chase by {c['follow_up_date']}"
        )
    budget = hearth.household.grocery_budget
    if budget:
        spent = grocery_spend(hearth, today.strftime("%Y-%m"))
        money_lines.append(
            f"* Groceries this month: {cash(spent)} of {cash(money(budget))}"
            f" ({round(float(spent) / budget * 100)}%)"
        )
    if money_lines:
        lines += ["", "Money"] + money_lines

    lines += ["", "Nothing is paid, and nothing is sent to anyone else, without your approval or a"]
    lines += ["standing rule you made. Open the Hearth dashboard for the details."]
    subject = f"Hearth: your week ({week_key(today)})"
    return subject, "\n".join(lines)
