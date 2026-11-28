"""Every tool Hearth has, its tier, and which document types may use it.

Design rules enforced here, in code:
- Tools take facts from the run's validated artifacts, not from the model. The
  planner names a plan or writes a note; it never supplies an account number,
  an amount, a URL or an email address.
- The planner can only *request* irreversible actions. The three irreversible
  tools (confirm a switch, pay a bill, send an email) are never offered to the
  model; code runs them after a human approves, through the same policy engine.
"""

from __future__ import annotations

from hearth.tools.base import ToolSpec
from hearth.tools.env import ToolEnv
from hearth.tools.handlers import (
    bank,
    common,
    followups,
    ledger,
    notify,
    outbox,
    portal,
    travel_groceries,
)

__all__ = [
    "CODE_ONLY",
    "IRREVERSIBLE",
    "SANDBOX_ONLY",
    "SCOPES",
    "ToolEnv",
    "build_tools",
    "scope_for",
]

BASE = ["brief_add", "finish_run"]
SCOPES: dict[str, list[str]] = {
    "renewal_offer": BASE
    + [
        "calendar_add_reminder",
        "portal_get_account",
        "portal_prepare_switch",
        "portal_get_quote",
        "portal_cancel_quote",
        "request_switch_approval",
        "ledger_record_renewal",
        "outbox_draft_email",
        "request_send_approval",
    ],
    "bill": BASE
    + [
        "calendar_add_reminder",
        "ledger_record_bill",
        "outbox_draft_email",
        "request_payment_approval",
        "request_send_approval",
    ],
    "bank_statement": BASE + ["ledger_import_transactions"],
    "call_note": BASE + ["calendar_add_reminder", "ledger_record_claim"],
    "supplier_reply": BASE + ["ledger_settle_switch"],
    "travel_booking": BASE + ["trip_record", "ledger_record_refund"],
    "receipt": BASE + ["ledger_record_receipt"],
    "other": BASE,
}
RECORD_ONLY = {
    "renewal_offer": ["ledger_record_renewal"],
    "bill": ["ledger_record_bill"],
    "call_note": ["ledger_record_claim"],
}
IRREVERSIBLE = ["portal_confirm_switch", "bank_pay_bill", "outbox_send"]
# Run by code, never offered to the model: real-mode notifications and the follow-up
# playbooks (agent/followup.py).
CODE_ONLY = [
    "bank_find_payment",
    "notify_household",
    "digest_send",
    "ledger_mark_bill_paid",
    "ledger_reschedule_claim",
    "approvals_reask",
    "approvals_lapse",
    "ledger_mark_refund_received",
]
# Only the sandbox has a portal and a bank Hearth can drive.
SANDBOX_ONLY = {
    "bank_find_payment",
    "portal_get_account",
    "portal_prepare_switch",
    "portal_get_quote",
    "portal_cancel_quote",
    "request_switch_approval",
    "request_payment_approval",
}


def scope_for(doc_type: str, account_known: bool, real: bool = False) -> list[str]:
    if account_known or doc_type in ("bank_statement", "other", "travel_booking", "receipt"):
        scope = SCOPES.get(doc_type, BASE)
    elif doc_type == "call_note":
        scope = BASE  # a call about someone else's business: file it, log no claim
    else:
        scope = BASE + RECORD_ONLY.get(doc_type, [])
    return [t for t in scope if not (real and t in SANDBOX_ONLY)]


def build_tools(env: ToolEnv) -> list[ToolSpec]:
    """Every tool, from every area (tools/handlers/)."""
    specs: list[ToolSpec] = []
    for area in (common, portal, ledger, bank, outbox, travel_groceries, notify, followups):
        specs += area.specs(env)
    return specs
