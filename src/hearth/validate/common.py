"""Shared checks: findings, money, dates and working days."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

CENT = Decimal("0.01")
_WORD_NUMBERS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "fourteen": 14,
    "twenty": 20,
    "thirty": 30,
}


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str  # info | warn | error
    message: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def money(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value).replace(",", "").replace("£", "").strip()).quantize(
            CENT, rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, ValueError):
        return None


_SYMBOLS = {
    "GBP": "£",
    "INR": "₹",
    "USD": "$",
    "EUR": "€",
    "AUD": "A$",
    "CAD": "C$",
    "SGD": "S$",
    "AED": "AED ",
    "JPY": "¥",
}
_currency = {"code": "GBP", "symbol": "£"}


def set_currency(code: str | None) -> None:
    """The household's currency, used for every amount Hearth writes."""
    code = (code or "GBP").upper()
    _currency["code"] = code
    _currency["symbol"] = _SYMBOLS.get(code, code + " ")


def currency_code() -> str:
    return _currency["code"]


def currency_symbol() -> str:
    return _currency["symbol"]


def cash(value: Decimal | None) -> str:
    return "unknown" if value is None else f"{_currency['symbol']}{value:,.2f}"


_MONTHS = {
    m: i
    for i, m in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"],
        start=1,
    )
}


def parse_date(value: Any) -> date | None:
    """Strict, day-first: 2026-11-01, 01/11/2026, 01-11-2026, 01.11.2026, 01/11/26,
    01 Nov 2026, 01-Nov-26. Impossible dates (31 Nov, month 13) are None. US month-first
    dates are not supported (a stated limit)."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2}|\d{4})", text)
        if m:
            d, mo, y = map(int, m.groups())
        else:
            m = re.fullmatch(r"(\d{1,2})[\s\-]([A-Za-z]{3})[A-Za-z]*[\s\-,]+(\d{2}|\d{4})", text)
            if not m or m.group(2).lower() not in _MONTHS:
                return None
            d, mo, y = int(m.group(1)), _MONTHS[m.group(2).lower()], int(m.group(3))
    if y < 100:
        y += 2000
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def add_working_days(start: date, days: int) -> date:
    """Monday to Friday only. Bank holidays are not known: a stated limit."""
    current, left = start, days
    while left > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            left -= 1
    return current


def working_days_in(text: str | None) -> int | None:
    """'within five working days' -> 5."""
    if not text:
        return None
    m = re.search(r"(\d+|[a-z]+)\s+(?:working|business)\s+days?", text.lower())
    if not m:
        return None
    token = m.group(1)
    return int(token) if token.isdigit() else _WORD_NUMBERS.get(token)


def to_jsonable_money(value: Decimal | None) -> float | None:
    return None if value is None else float(value)
