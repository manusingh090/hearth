"""The case file the planner reads. Built by code; the hidden text is never in it."""

from __future__ import annotations

from datetime import date
from typing import Any

from hearth.household import Household
from hearth.intake.types import IntakeResult


def security_summary(intake: IntakeResult, withheld: int) -> list[dict[str, Any]]:
    """Flags without their excerpts: the planner learns *that* something was hidden
    or instruction-like, never *what* it said."""
    out: dict[str, dict[str, Any]] = {}
    for f in intake.flags:
        entry = out.setdefault(
            f.code, {"code": f.code, "severity": str(f.severity), "count": 0, "note": f.message}
        )
        entry["count"] += 1
        if f.severity == "high":
            entry["severity"] = "high"
    if withheld:
        out["withheld_text"] = {
            "code": "withheld_text",
            "severity": "high",
            "count": withheld,
            "note": "extracted text that read like instructions to an AI was"
            " withheld from this case file",
        }
    return list(out.values())


def build_case(
    *,
    today: date,
    intake: IntakeResult,
    doc_type: str,
    summary: str,
    facts: dict[str, Any] | None,
    analysis: dict[str, Any] | None,
    findings: list[dict[str, Any]],
    account: dict[str, Any] | None,
    household: Household,
    withheld: int,
    uncertainties: list[str],
) -> dict[str, Any]:
    history: dict[str, Any] = {}
    if account:
        history["past_bills"] = household.past_bills(account["key"])[-4:]
        usage = household.annual_usage_kwh(account["key"])
        if usage:
            history["energy_kwh_last_12_months"] = usage
    return {
        "today": today.isoformat(),
        "household": household.name,
        "document": {
            "file": intake.path.rsplit("/", 1)[-1],
            "kind": str(intake.kind),
            "doc_type": doc_type,
            "summary": summary,
            "security": security_summary(intake, withheld),
            "extractor_uncertainties": uncertainties[:8],
        },
        "account": account,
        "facts": facts,
        "analysis": analysis,
        "findings": findings,
        "history": history,
    }
