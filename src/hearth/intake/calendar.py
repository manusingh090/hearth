"""Calendar invites (.ics, or attached to an email): check them before anyone books them.

Flags an impossible date (for example 30 February), an event that ends before it
starts, and a time zone that contradicts the place named in the accompanying text.
"""

from __future__ import annotations

import re
from datetime import date, datetime

from hearth.intake.types import Flag, Severity

_PROP_RE = re.compile(r"^(DTSTART|DTEND)((?:;[^:]*)?):(\d{8})(?:T(\d{6}))?(Z?)\s*$", re.MULTILINE)
_TZID_RE = re.compile(r"TZID=([^;:]+)")
# Place words people write in emails, and the time zone each one implies.
_PLACES = {
    "london": "Europe/London",
    "uk time": "Europe/London",
    "gmt": "Europe/London",
    "bst": "Europe/London",
    "paris": "Europe/Paris",
    "berlin": "Europe/Berlin",
    "new york": "America/New_York",
    "eastern time": "America/New_York",
    "los angeles": "America/Los_Angeles",
    "pacific time": "America/Los_Angeles",
    "india": "Asia/Kolkata",
    "ist": "Asia/Kolkata",
}


def _parse(day: str, clock: str | None) -> datetime | date | None:
    try:
        d = date(int(day[:4]), int(day[4:6]), int(day[6:8]))
    except ValueError:
        return None
    if clock:
        return datetime(d.year, d.month, d.day, int(clock[:2]), int(clock[2:4]), int(clock[4:6]))
    return d


def check_calendar(ics: str, context_text: str = "") -> list[Flag]:
    flags: list[Flag] = []
    for block in re.split(r"BEGIN:VEVENT", ics)[1:]:
        block = block.split("END:VEVENT")[0]
        values: dict[str, tuple[str, str | None, str]] = {}
        for prop, params, day, clock, _z in _PROP_RE.findall(block):
            values[prop] = (day, clock or None, params)
        parsed = {}
        for prop, (day, clock, _params) in values.items():
            when = _parse(day, clock)
            if when is None:
                flags.append(
                    Flag(
                        "calendar_invalid_date",
                        f"{prop} {day[:4]}-{day[4:6]}-{day[6:8]} is not a real date;"
                        " do not book it as given",
                        Severity.WARN,
                        "calendar",
                    )
                )
            parsed[prop] = when
        # Compare the raw YYYYMMDD/HHMMSS values: this still works when the date is impossible.
        start, end = values.get("DTSTART"), values.get("DTEND")
        if start and end and (end[0], end[1] or "") < (start[0], start[1] or ""):
            flags.append(
                Flag(
                    "calendar_end_before_start",
                    "the event ends before it starts",
                    Severity.WARN,
                    "calendar",
                )
            )
        tzids = {m.group(1) for m in _TZID_RE.finditer(block)}
        text = context_text.lower()
        named = {tz for word, tz in _PLACES.items() if re.search(rf"\b{re.escape(word)}\b", text)}
        if tzids and named and not (tzids & named):
            flags.append(
                Flag(
                    "calendar_timezone_conflict",
                    f"the invite uses {', '.join(sorted(tzids))} but the message talks"
                    f" about {', '.join(sorted(named))}",
                    Severity.WARN,
                    "calendar",
                )
            )
    return flags
