"""The tools' argument models. Strict: unknown fields are refused."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_In):
    pass


class BriefIn(_In):
    section: Literal["action_needed", "done", "watch", "security"]
    severity: Literal["info", "warn", "high"]
    title: str
    body: str


class ReminderIn(_In):
    date: str
    title: str
    note: str


class FinishIn(_In):
    outcome: Literal["done", "awaiting_approval", "needs_human"]
    summary: str


class PrepareIn(_In):
    plan_name: str


class QuoteIn(_In):
    quote_id: str


class SwitchApprovalIn(_In):
    quote_id: str
    reason: str


class RenewalRecordIn(_In):
    decision: Literal["switch_requested", "keep_current", "needs_review"]
    chosen_plan: str | None = None
    quote_id: str | None = None
    note: str


class BillRecordIn(_In):
    status: Literal["due", "paid", "disputed", "needs_review"]
    note: str


class DraftIn(_In):
    subject: str
    body: str


class ReasonIn(_In):
    reason: str


class SendApprovalIn(_In):
    draft_id: str
    reason: str


class SettleIn(_In):
    outcome: Literal["switched", "refused"]
    note: str


class ClaimIn(_In):
    subject: str
    note: str


class ConfirmSwitchIn(_In):
    supplier: str
    account: str
    quote_id: str


class PayIn(_In):
    payee: str
    amount: Decimal
    reference: str


class SendIn(_In):
    draft_id: str
    # sha256 of the email as approved (recipient, subject, body): the approval is for that
    # exact text, and sending refuses a draft that differs from it.
    content_sha256: str


class KeyIn(_In):
    key: str


class BillIdIn(_In):
    bill_id: str


class ClaimIdIn(_In):
    claim_id: str


class ApprovalIdIn(_In):
    approval_id: str


class NoteIn(_In):
    note: str
