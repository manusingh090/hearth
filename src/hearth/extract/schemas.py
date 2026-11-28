"""What the extractor may return: facts only, no opinions or instructions.

There is deliberately no field for a recommendation, a decision or an action, so
a document cannot steer Hearth through the extractor. Numbers are copied as
printed; checking them is the validators' job, in code.

Parsing is tolerant of format (unknown keys dropped, missing ones defaulted,
enum case folded) but not of content: types are still enforced.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, field_validator


class _Facts(BaseModel):
    model_config = ConfigDict(extra="ignore")


def _fold(value: Any) -> Any:
    return (
        value.strip().lower().replace(" ", "_").replace("-", "_")
        if isinstance(value, str)
        else value
    )


class Plan(_Facts):
    name: str
    is_current: bool | None = None
    unit_rate_pence_per_kwh: float | None = None
    standing_charge_pence_per_day: float | None = None
    monthly_price: float | None = None
    annual_price: float | None = None
    supplier_estimated_annual_cost: float | None = None
    contract_months: int | None = None
    exit_fee: float | None = None
    speed_mbps: float | None = None
    price_ends_at_renewal: bool | None = None


class RenewalFacts(_Facts):
    supplier_name: str | None = None
    account_reference: str | None = None
    service_kind: Literal["energy", "broadband", "phone", "insurance", "water", "other"] | None = (
        None
    )
    renewal_date: str | None = None
    current_plan_name: str | None = None
    currency: str | None = None
    plans: list[Plan] = []

    _fold_kind = field_validator("service_kind", mode="before")(_fold)


class LineItem(_Facts):
    description: str
    amount: float | None = None


class BillFacts(_Facts):
    supplier_name: str | None = None
    account_reference: str | None = None
    bill_reference: str | None = None
    customer_name: str | None = None
    period_start: str | None = None
    period_end: str | None = None
    line_items: list[LineItem] = []
    subtotal: float | None = None
    tax_rate_percent: float | None = None
    tax_amount: float | None = None
    total_due: float | None = None
    due_date: str | None = None
    currency: str | None = None


class CallStatement(_Facts):
    speaker: str | None = None
    kind: Literal["fact", "promise", "request", "status", "other"] = "other"
    text: str

    _fold_kind = field_validator("kind", mode="before")(_fold)


class CallFacts(_Facts):
    organisation: str | None = None
    call_date: str | None = None
    policy_or_account_reference: str | None = None
    subject: str | None = None
    claimed_amount: float | None = None
    promised_follow_up: str | None = None
    follow_up_working_days: int | None = None
    outcome_stated_by_organisation: str | None = None
    statements: list[CallStatement] = []


class ReplyFacts(_Facts):
    """A supplier answering something the household asked (a plan change, for example)."""

    supplier_name: str | None = None
    account_reference: str | None = None
    confirms_switch: bool | None = None
    refuses_switch: bool | None = None
    plan_name: str | None = None
    effective_date: str | None = None
    asks_household_to: str | None = None


class TravelSegment(_Facts):
    kind: str | None = None  # flight, train, hotel, car, other
    from_place: str | None = None
    to_place: str | None = None
    start: str | None = None  # "YYYY-MM-DD HH:MM" or "YYYY-MM-DD"
    end: str | None = None
    carrier: str | None = None
    number: str | None = None


class TravelFacts(_Facts):
    """A travel booking, change or cancellation."""

    provider_name: str | None = None
    booking_reference: str | None = None
    status: str | None = None  # confirmed, changed, cancelled
    travellers: list[str] = []
    segments: list[TravelSegment] = []
    total_price: float | None = None
    refund_amount: float | None = None
    refund_promised_by: str | None = None
    check_in_opens: str | None = None
    currency: str | None = None


class ReceiptItem(_Facts):
    name: str
    quantity: float | None = None
    unit_price: float | None = None
    line_total: float | None = None


class ReceiptFacts(_Facts):
    """A shop receipt (groceries)."""

    store_name: str | None = None
    purchase_date: str | None = None
    items: list[ReceiptItem] = []
    total: float | None = None
    currency: str | None = None


DocType = Literal[
    "renewal_offer",
    "bill",
    "call_note",
    "supplier_reply",
    "travel_booking",
    "receipt",
    "bank_statement",
    "other",
]


class Extraction(_Facts):
    doc_type: DocType
    summary: str = ""
    renewal: RenewalFacts | None = None
    bill: BillFacts | None = None
    call: CallFacts | None = None
    reply: ReplyFacts | None = None
    travel: TravelFacts | None = None
    receipt: ReceiptFacts | None = None
    uncertainties: list[str] = []

    _fold_type = field_validator("doc_type", mode="before")(_fold)
