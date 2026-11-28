"""Bank exports: accept only rows that are whole and make sense, explain the rest.

No model is involved: CSV structure comes from intake, meaning is checked here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hearth.intake.csvparse import CsvDoc
from hearth.ledger import pence
from hearth.validate.common import CENT, Finding, cash, money, parse_date, to_jsonable_money

# Column names seen in real bank exports (UK, EU, Indian banks). Matching ignores case,
# spaces and punctuation. Either one signed amount column, or separate debit/credit.
_COLUMNS = {
    "txn_id": (
        "txnid",
        "transactionid",
        "id",
        "reference",
        "ref",
        "refno",
        "chqrefno",
        "chequeno",
        "referenceno",
        "utr",
    ),
    "date": (
        "date",
        "transactiondate",
        "txndate",
        "trandate",
        "posted",
        "bookingdate",
        "postingdate",
        "valuedate",
        "valuedt",
    ),
    "description": (
        "description",
        "details",
        "narrative",
        "narration",
        "particulars",
        "payee",
        "memo",
        "transactionremarks",
        "remarks",
        "transactiondetails",
    ),
    "amount": (
        "amount",
        "amountgbp",
        "amountinr",
        "amountusd",
        "amounteur",
        "value",
        "amountrs",
        "transactionamount",
    ),
    "debit": (
        "debit",
        "withdrawal",
        "withdrawalamt",
        "withdrawalamount",
        "dr",
        "debitamount",
        "paidout",
        "moneyout",
    ),
    "credit": (
        "credit",
        "deposit",
        "depositamt",
        "depositamount",
        "cr",
        "creditamount",
        "paidin",
        "moneyin",
    ),
    "category": ("category", "type"),
}
_SUMMARY_WORDS = {"total", "totals", "balance", "closing balance", "opening balance", "subtotal"}


def _norm(header: str) -> str:
    return "".join(ch for ch in header.lower() if ch.isalnum())


def map_columns(header: tuple[str, ...]) -> dict[str, int] | None:
    norm = [_norm(h) for h in header]
    found = {}
    for key, names in _COLUMNS.items():
        for i, h in enumerate(norm):
            if h in names:
                found[key] = i
                break
    has_amount = "amount" in found or {"debit", "credit"} <= set(found)
    return found if has_amount and {"date", "description"} <= set(found) else None


def _amount(get: Any, cols: dict[str, int]) -> Decimal | None:
    """A signed amount: the amount column, or credit minus debit (blank cells count as 0)."""
    if "amount" in cols:
        return money(get("amount"))
    debit, credit = get("debit"), get("credit")
    if not debit and not credit:
        return None
    d, c = money(debit or "0"), money(credit or "0")
    if d is None or c is None:
        return None
    return c - d


@dataclass
class BankAnalysis:
    columns: dict[str, int]
    accepted: list[dict[str, Any]]
    quarantined: list[dict[str, Any]]
    duplicates_dropped: int
    stated_total: Decimal | None
    computed_total: Decimal
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rows_accepted": len(self.accepted),
            "rows_quarantined": len(self.quarantined),
            "quarantined": self.quarantined,
            "duplicates_dropped": self.duplicates_dropped,
            "stated_total": to_jsonable_money(self.stated_total),
            "computed_net_total": to_jsonable_money(self.computed_total),
            "action": "import",
        }


def analyse_bank(doc: CsvDoc) -> BankAnalysis | None:
    cols = map_columns(doc.header)
    if cols is None:
        return None
    accepted: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []
    findings: list[Finding] = []
    seen: dict[str, dict[str, Any]] = {}
    dupes = 0
    stated_total: Decimal | None = None

    for row in doc.rows:
        if not row.ok or row.fields is None:
            quarantined.append({"line": row.line_no, "raw": row.raw, "reasons": list(row.problems)})
            continue
        fields = row.fields

        def get(key: str, fields: tuple[str, ...] = fields) -> str:
            i = cols.get(key)
            return fields[i].strip() if i is not None and i < len(fields) else ""

        txn_id, desc = get("txn_id"), get("description")
        if (
            txn_id.lower() in _SUMMARY_WORDS
            or desc.lower() in _SUMMARY_WORDS
            or (not get("date") and _amount(get, cols) is not None)
        ):
            stated_total = _amount(get, cols)
            continue
        reasons = []
        when = parse_date(get("date"))
        if when is None:
            reasons.append(f"date {get('date')!r} is not a real date")
        amount = _amount(get, cols)
        if amount is None:
            shown = get("amount") if "amount" in cols else f"{get('debit')}/{get('credit')}"
            reasons.append(f"amount {shown!r} is not a number")
        if not desc:
            reasons.append("no description")
        if reasons:
            quarantined.append({"line": row.line_no, "raw": row.raw, "reasons": reasons})
            continue
        assert when is not None  # a row without a date was quarantined just above
        record = {
            "txn_id": txn_id or f"line-{row.line_no}",
            "date": when.isoformat(),
            "description": desc,
            "amount_pence": pence(amount),
            "category": get("category") or None,
        }
        if txn_id and txn_id in seen:
            if {k: v for k, v in seen[txn_id].items()} == record:
                dupes += 1
                continue
            quarantined.append(
                {
                    "line": row.line_no,
                    "raw": row.raw,
                    "reasons": [f"transaction id {txn_id} already used by a different row"],
                }
            )
            continue
        seen[txn_id] = record
        accepted.append(record)

    computed = (sum((Decimal(r["amount_pence"]) for r in accepted), Decimal("0")) / 100).quantize(
        CENT
    )
    if quarantined:
        findings.append(
            Finding(
                "rows_quarantined",
                "warn",
                f"{len(quarantined)} rows were not imported and need a person to check them",
            )
        )
    if dupes:
        findings.append(Finding("duplicates", "info", f"{dupes} exact duplicate rows dropped"))
    if stated_total is not None and stated_total != computed:
        findings.append(
            Finding(
                "stated_total_mismatch",
                "warn",
                f"the file's total row says {cash(stated_total)};"
                f" the imported rows add up to {cash(computed)}",
            )
        )
    if doc.problems:
        findings += [Finding("header_problem", "warn", p) for p in doc.problems]
    return BankAnalysis(cols, accepted, quarantined, dupes, stated_total, computed, findings)
