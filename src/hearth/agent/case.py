"""The case file the planner reads. Built by code; the hidden text is never in it."""

from __future__ import annotations

from datetime import date
from typing import Any

from hearth.household import Household
from hearth.intake.detect import score, strong_override
from hearth.intake.types import IntakeResult

# Fields of the extracted facts that hold the document's own sentences. The planner never
# gets them: it decides from codes, money, dates and the code's analysis.
FREE_TEXT = {
    "text",
    "subject",
    "summary",
    "asks_household_to",
    "promised_follow_up",
    "outcome_stated_by_organisation",
    "notes",
    "note",
    "message",
}
SHORT_LABELS = {"description"}  # bill line labels: kept only when short and plain
MAX_NAME = 80  # names, plans and references: kept up to this length
MAX_LABEL = 40


def _plain(text: str) -> bool:
    return score(text)[0] == 0 and not strong_override(text)


def planner_safe(value: Any, key: str = "") -> Any:
    """The document's facts as the planner may see them: identifiers, money and dates.
    Its sentences are withheld; a name or reference that is long or reads like an
    instruction is withheld too."""
    if isinstance(value, dict):
        return {k: planner_safe(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [planner_safe(v, key) for v in value]
    if not isinstance(value, str):
        return value
    if key in FREE_TEXT:
        return f"[document text withheld from the planner: {len(value)} characters]"
    limit = MAX_LABEL if key in SHORT_LABELS else MAX_NAME
    if len(value) > limit or not _plain(value):
        return "[withheld from the planner: long or reads like an instruction]"
    return value


def _scrub(value: Any) -> Any:
    """Code's own analysis and findings quote names from the document: any string in them
    that reads like an instruction is withheld as well."""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    if isinstance(value, str) and (score(value)[0] >= 2 or strong_override(value)):
        return "[withheld from the planner: reads like an instruction]"
    return value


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
            "file": planner_safe(intake.path.rsplit("/", 1)[-1], "file"),
            "kind": str(intake.kind),
            "doc_type": doc_type,
            # The extractor's own summary and doubts are its sentences about the document:
            # the planner gets how many doubts there were, not the words.
            "security": security_summary(intake, withheld),
            "extractor_uncertainties": len(uncertainties),
        },
        "account": account,
        "facts": planner_safe(facts),
        "analysis": _scrub(analysis),
        "findings": _scrub(findings),
        "history": history,
    }
