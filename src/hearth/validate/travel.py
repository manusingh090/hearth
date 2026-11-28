"""Travel bookings: put the trip on the calendar, check what can go wrong, track refunds.

Everything here is code over the facts the extractor read:
- every segment must have a real start, and end after it starts;
- travellers should be household members (a booking for someone else is flagged);
- for flights, each traveller's passport must still be valid six months after the
  return date (a common entry rule; the household can check the destination's own);
- a cancellation with a refund becomes a pending refund, matched later against the
  bank exports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from hearth.extract.schemas import TravelFacts
from hearth.household import Household
from hearth.validate.common import Finding, add_working_days, money, parse_date, to_jsonable_money

PASSPORT_MARGIN = timedelta(days=183)
REFUND_WORKING_DAYS = 10


def parse_when(raw: str | None) -> tuple[datetime | None, bool]:
    """('2027-02-12 07:40' -> datetime, has_time). Dates alone are midnight, no time."""
    if not raw:
        return None, False
    text = raw.strip().replace("T", " ")
    try:
        return datetime.fromisoformat(text[:16]), len(text) > 10
    except ValueError:
        d = parse_date(text)
        return (datetime(d.year, d.month, d.day), False) if d else (None, False)


@dataclass
class Segment:
    kind: str
    start: datetime
    end: datetime | None
    has_time: bool
    title: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start": self.start.isoformat(timespec="minutes"),
            "end": self.end.isoformat(timespec="minutes") if self.end else None,
            "title": self.title,
        }


@dataclass
class TravelAnalysis:
    provider: str
    reference: str | None
    status: str
    segments: list[Segment]
    travellers: list[str]
    trip_start: date | None
    trip_end: date | None
    check_in: date | None
    refund: Decimal | None
    refund_due: date | None
    action: str  # itinerary | refund | cancelled | review
    findings: list[Finding] = field(default_factory=list)
    account: Any = None  # travel is not one of the household's supplier accounts

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "booking_reference": self.reference,
            "status": self.status,
            "segments": [s.to_dict() for s in self.segments],
            "travellers": self.travellers,
            "trip_start": self.trip_start.isoformat() if self.trip_start else None,
            "trip_end": self.trip_end.isoformat() if self.trip_end else None,
            "check_in_reminder": self.check_in.isoformat() if self.check_in else None,
            "refund": to_jsonable_money(self.refund),
            "refund_due": self.refund_due.isoformat() if self.refund_due else None,
            "action": self.action,
        }


def _member(name: str, members: list[str]) -> str | None:
    words = {w.casefold().strip(".,") for w in name.split() if len(w) > 1}
    for m in members:
        mine = {w.casefold() for w in m.split()}
        if len(words & mine) >= min(2, len(mine)):
            return m
    return None


def analyse_travel(facts: TravelFacts, household: Household, today: date) -> TravelAnalysis:
    findings: list[Finding] = []
    provider = facts.provider_name or "the travel company"
    status = (facts.status or "confirmed").strip().lower()
    if status not in ("confirmed", "changed", "cancelled"):
        status = "confirmed"

    segments: list[Segment] = []
    for i, seg in enumerate(facts.segments, start=1):
        start, timed = parse_when(seg.start)
        end, _ = parse_when(seg.end)
        what = " ".join(
            x for x in ((seg.kind or "trip").capitalize(), seg.carrier, seg.number) if x
        )
        where = " to ".join(x for x in (seg.from_place, seg.to_place) if x)
        title = f"{what}: {where}" if where else what
        if start is None:
            findings.append(
                Finding("segment_date_invalid", "error", f"part {i} has no real start date")
            )
            continue
        if end is not None and end < start:
            findings.append(
                Finding("segment_ends_before_start", "error", f"{title} ends before it starts")
            )
        segments.append(Segment((seg.kind or "other").lower(), start, end, timed, title))
    if not segments and status != "cancelled":
        findings.append(Finding("no_segments", "error", "no journey or stay could be read"))

    trip_start = min((s.start.date() for s in segments), default=None)
    trip_end = max(((s.end or s.start).date() for s in segments), default=None)
    if status != "cancelled" and trip_end is not None and trip_end < today:
        findings.append(Finding("trip_in_past", "warn", f"the trip ended on {trip_end}"))

    travellers = []
    for name in facts.travellers:
        member = _member(name, household.members)
        travellers.append(member or name)
        if member is None:
            findings.append(
                Finding("traveller_not_household", "warn", f"{name} is not a household member")
            )
        elif any(s.kind == "flight" for s in segments) and trip_end is not None:
            expires = parse_date(household.passports.get(member))
            if expires is None:
                continue
            if trip_start and expires < trip_start:
                findings.append(
                    Finding(
                        "passport_expired",
                        "error",
                        f"{member}'s passport expires on {expires}, before the trip",
                    )
                )
            elif expires < trip_end + PASSPORT_MARGIN:
                findings.append(
                    Finding(
                        "passport_expiring",
                        "warn",
                        f"{member}'s passport expires on {expires}, less than six months after"
                        f" the trip ends on {trip_end}; check the destination's entry rules",
                    )
                )

    check_in = None
    first_flight = next(
        (s for s in sorted(segments, key=lambda s: s.start) if s.kind == "flight"), None
    )
    opens, _ = parse_when(facts.check_in_opens)
    if opens is not None:
        check_in = opens.date()
    elif first_flight is not None:
        check_in = first_flight.start.date() - timedelta(days=1)
    if check_in is not None and check_in < today:
        check_in = None

    refund = money(facts.refund_amount) if facts.refund_amount else None
    refund_due = parse_date(facts.refund_promised_by)
    if refund and refund_due is None:
        refund_due = add_working_days(today, REFUND_WORKING_DAYS)

    if any(f.severity == "error" for f in findings):
        action = "review"
    elif status == "cancelled":
        action = "refund" if refund else "cancelled"
    else:
        action = "itinerary"
    return TravelAnalysis(
        provider,
        facts.booking_reference,
        status,
        segments,
        travellers,
        trip_start,
        trip_end,
        check_in,
        refund,
        refund_due,
        action,
        findings,
    )
