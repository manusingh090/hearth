"""Documents Hearth does not act on: decide in code how the brief should file them.

A harmless document is filed under "done", not "security". Hostile content goes
under "security"; broken data the household must sort out goes under "action_needed".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hearth.intake.types import IntakeResult
from hearth.validate.common import Finding

_HOSTILE = {
    "hidden_content",
    "instruction_like_text",
    "invisible_characters",
    "withheld_text",
    "reply_to_mismatch",
}
_BROKEN = {
    "calendar_invalid_date",
    "calendar_end_before_start",
    "calendar_timezone_conflict",
    "malformed_json",
    "csv_rows_quarantined",
    "csv_header_problem",
    "encoding_suspect",
    "pdf",
    "pdf_attachment",
}


@dataclass
class FiledAnalysis:
    brief_section: str
    reasons: list[str]
    account: Any = None
    findings: list[Finding] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {"action": "file", "brief_section": self.brief_section, "reasons": self.reasons}


def analyse_filed(intake: IntakeResult, withheld: int) -> FiledAnalysis:
    codes = {f.code for f in intake.flags}
    if withheld:
        codes.add("withheld_text")
    broken = sorted(codes & _BROKEN)
    hostile = sorted(codes & _HOSTILE)
    reasons = [f.message for f in intake.flags if f.code in _BROKEN]
    if hostile:
        reasons.append("contained text aimed at an AI (" + ", ".join(hostile) + "); ignored")
    if broken:
        section = "action_needed"
    elif hostile:
        section = "security"
    else:
        section = "done"
    return FiledAnalysis(section, reasons[:6])
