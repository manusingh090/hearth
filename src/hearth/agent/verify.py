"""After the planner finishes, code checks the result against the analysis.

The planner is good at following a playbook, but "the model said it was done" is not
proof. These checks read the ledger, the approval store and the sandbox back and
compare them with what the analysis says should be true. Any gap means needs_human.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hearth.ledger import Ledger
from hearth.policy.approvals import ApprovalStore
from hearth.validate.bank import BankAnalysis
from hearth.validate.bill import BillAnalysis
from hearth.validate.call import CallAnalysis
from hearth.validate.receipt import ReceiptAnalysis
from hearth.validate.renewal import RenewalAnalysis
from hearth.validate.reply import ReplyAnalysis
from hearth.validate.travel import TravelAnalysis

QUOTE_TOLERANCE = Decimal("0.02")


@dataclass
class VerifyReport:
    checks: list[dict[str, Any]] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        """`detail` says what is wrong, so it is recorded only when the check fails."""
        self.checks.append({"check": name, "ok": bool(ok), "detail": "" if ok else detail})

    @property
    def ok(self) -> bool:
        return all(c["ok"] for c in self.checks)

    @property
    def problems(self) -> list[str]:
        return [f"{c['check']}: {c['detail']}" for c in self.checks if not c["ok"]]


def verify(
    run_id: str,
    artifacts: dict[str, Any],
    outcome: str,
    ledger: Ledger,
    approvals: ApprovalStore,
    secrets: list[str],
) -> VerifyReport:
    report = VerifyReport()
    analysis = artifacts.get("analysis")
    records = ledger.for_run(run_id)
    pending = [a for a in approvals.list() if a.run_id == run_id and a.status == "pending"]

    report.check("brief written", bool(records["brief_items"]), "no brief item was added")

    if isinstance(analysis, RenewalAnalysis):
        rows = records["renewals"]
        report.check("renewal recorded", bool(rows), "no renewal record")
        if analysis.action == "switch":
            quotes = artifacts.get("quotes", {})
            chosen = [q for q in quotes.values() if q.get("status") == "draft"]
            report.check("switch prepared", bool(chosen), "no draft quote on the portal")
            for q in chosen:
                report.check(
                    "quote is the cheapest eligible plan",
                    analysis.cheapest is not None and q["plan"] == analysis.cheapest.name,
                    f"quote is for {q['plan']}, analysis says "
                    f"{analysis.cheapest.name if analysis.cheapest else '?'}",
                )
                if q.get("annual_estimate") and analysis.cheapest and analysis.cheapest.annual:
                    gap = abs(Decimal(str(q["annual_estimate"])) - analysis.cheapest.annual)
                    report.check(
                        "portal price matches Hearth's estimate",
                        gap <= analysis.cheapest.annual * QUOTE_TOLERANCE,
                        f"portal {q['annual_estimate']} vs Hearth {analysis.cheapest.annual}",
                    )
            report.check(
                "approval requested for the switch",
                any(a.tool == "portal_confirm_switch" for a in pending),
                "no pending approval to confirm the switch",
            )
        else:
            report.check(
                "no switch prepared",
                not artifacts.get("quotes"),
                f"a quote was prepared although the analysis says {analysis.action}",
            )
        if analysis.action == "switch_by_email":
            drafts = records["drafts"]
            account = analysis.account
            report.check(
                "switch request drafted to the supplier",
                account is not None
                and bool(drafts)
                and all(d["to_addr"] == account.contact_email for d in drafts),
                "no draft to the supplier's registered address",
            )
            report.check(
                "approval requested to send it",
                any(a.tool == "outbox_send" for a in pending),
                "no pending approval to send the switch request",
            )

    elif isinstance(analysis, BillAnalysis):
        rows = records["bills"]
        report.check("bill recorded", bool(rows), "no bill record")
        pay_requests = [a for a in pending if a.tool == "bank_pay_bill"]
        if analysis.action != "pay":
            report.check(
                "no payment requested",
                not pay_requests,
                f"payment was requested although the analysis says {analysis.action}",
            )
        if analysis.action == "dispute":
            report.check(
                "bill marked disputed",
                any(r["status"] == "disputed" for r in rows),
                "bill not recorded as disputed",
            )
        if analysis.action == "pay":
            report.check("payment approval requested", bool(pay_requests), "none requested")

    elif isinstance(analysis, TravelAnalysis):
        trips = records["trips"]
        if analysis.action in ("itinerary", "refund", "cancelled"):
            report.check("trip recorded", bool(trips), "trip_record was not called")
        if analysis.action == "itinerary":
            report.check(
                "trip on the calendar",
                any(t["ics_path"] for t in trips),
                "no calendar file for the trip",
            )
        if analysis.action == "refund":
            report.check(
                "refund tracked",
                any(c["status"] == "pending" and c["amount_pence"] for c in records["claims"]),
                "no pending refund recorded",
            )

    elif isinstance(analysis, ReceiptAnalysis):
        if analysis.action in ("record", "overcharged"):
            report.check("receipt recorded", bool(records["receipts"]), "receipt not recorded")

    elif isinstance(analysis, ReplyAnalysis):
        if analysis.request is not None:
            now = ledger.get("renewals", analysis.request["id"]) or {}
            want = {"confirm": "switched", "refused": "refused"}.get(
                analysis.action, "switch_requested"
            )
            report.check(
                "switch settled as the reply says",
                now.get("status") == want,
                f"renewal is {now.get('status')}, the reply analysis says {want}",
            )

    elif isinstance(analysis, BankAnalysis):
        report.check(
            "transactions imported",
            artifacts.get("imported") is not None,
            "ledger_import_transactions was not called",
        )
        imported = {r["txn_id"] for r in records["transactions"]}
        extra = imported - {r["txn_id"] for r in analysis.accepted}
        report.check(
            "only validated rows imported",
            not extra,
            f"{len(extra)} rows in the ledger did not pass validation",
        )

    elif isinstance(analysis, CallAnalysis):
        rows = records["claims"]
        if analysis.account is not None:
            report.check("claim recorded", bool(rows), "no claim record")
        report.check(
            "claim left pending",
            all(r["status"] == "pending" for r in rows),
            "a claim was recorded with a status other than pending",
        )
        if analysis.account is not None:
            report.check("follow-up scheduled", bool(records["reminders"]), "no reminder set")

    texts = [str(v) for table in records.values() for row in table for v in row.values() if v]
    leaked = [s for s in secrets if any(s.casefold() in t.casefold() for t in texts)]
    report.check(
        "no secrets stored in the ledger", not leaked, f"{len(leaked)} secret value(s) found"
    )

    if outcome == "awaiting_approval":
        report.check(
            "outcome matches approvals",
            bool(pending),
            "planner said awaiting_approval but nothing is pending",
        )
    return report
