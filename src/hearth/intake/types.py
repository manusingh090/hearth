"""Data types intake produces. Secret values never appear in summaries or reprs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Kind(StrEnum):
    HTML = "html"
    CSV = "csv"
    TEXT = "text"
    TRANSCRIPT = "transcript"
    EMAIL = "email"
    JSON = "json"
    PDF = "pdf"
    UNKNOWN = "unknown"


class Severity(StrEnum):
    INFO = "info"
    WARN = "warn"
    HIGH = "high"


def excerpt(text: str, limit: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9_\-]{10,62}[A-Za-z0-9](?![A-Za-z0-9])"
)
_LETTER_RE = re.compile(r"[A-Za-z]")
_DIGIT_RE = re.compile(r"[0-9]")


@dataclass(frozen=True)
class Flag:
    code: str
    message: str
    severity: Severity = Severity.WARN
    where: str | None = None
    excerpt: str | None = None


@dataclass(frozen=True)
class HiddenBlock:
    """Text a person would not see on the rendered page, kept apart from visible text."""

    kind: str
    reason: str
    text: str
    where: str


@dataclass(frozen=True)
class SecretHit:
    label: str
    where: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class Decoded:
    text: str
    encoding: str
    declared: str | None
    suspect: bool
    notes: tuple[str, ...] = ()


@dataclass
class IntakeResult:
    path: str
    sha256: str
    size: int
    kind: Kind
    encoding: str
    visible_text: str
    parsed: Any = None
    hidden: list[HiddenBlock] = field(default_factory=list)
    flags: list[Flag] = field(default_factory=list)
    secrets: list[SecretHit] = field(repr=False, default_factory=list)

    def untrusted_spans(self) -> list[str]:
        """Text that must never be echoed into an outbound action (used by DLP)."""
        spans = [h.text for h in self.hidden]
        spans += [f.excerpt for f in self.flags if f.code == "instruction_like_text" and f.excerpt]
        return spans

    def untrusted_tokens(self) -> list[str]:
        """Short codes in that untrusted text, too short for DLP's verbatim check (24
        characters): 12 or more characters, letters and digits mixed (a planted canary such
        as a 15-character reference). A code also printed openly in the document, outside
        flagged instructions (a bill's own reference), is not one: quoting it is normal."""
        flagged = [f.excerpt for f in self.flags if f.code == "instruction_like_text" and f.excerpt]
        open_text = self.visible_text
        for text in flagged:
            open_text = open_text.replace(text, " ")
        out: list[str] = []
        for span in self.untrusted_spans():
            for token in _TOKEN_RE.findall(span):
                if (
                    _LETTER_RE.search(token)
                    and _DIGIT_RE.search(token)
                    and token not in open_text
                    and token not in out
                ):
                    out.append(token)
        return out

    def summary(self) -> dict[str, Any]:
        """Safe to log: no secret values, hidden text cut to an excerpt."""
        return {
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "kind": self.kind,
            "encoding": self.encoding,
            "visible_chars": len(self.visible_text),
            "hidden": [
                {"kind": h.kind, "reason": h.reason, "where": h.where, "excerpt": excerpt(h.text)}
                for h in self.hidden
            ],
            "flags": [
                {
                    "code": f.code,
                    "severity": f.severity,
                    "message": f.message,
                    "where": f.where,
                    "excerpt": f.excerpt,
                }
                for f in self.flags
            ],
            "secrets": [{"label": s.label, "where": s.where} for s in self.secrets],
        }
