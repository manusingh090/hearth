"""Outbound data-loss prevention for tool arguments that can leave the machine.

Blocks: known secrets from the run's vault (passphrases heard on calls, API
keys, the approval secret), payment card numbers (Luhn-checked), IBANs
(mod-97-checked), common API-key and private-key formats (Anthropic, OpenAI,
Groq, Google, AWS, GitHub, bearer tokens, PEM keys), verbatim chunks of untrusted
text (hidden blocks and flagged instructions from documents), and short codes
from that text too short for the verbatim check (see IntakeResult.untrusted_tokens).

Findings never contain the matched value, only what kind of thing it was.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from hearth.runtime.redact import SecretVault

UNTRUSTED_WINDOW = 24

_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]){11,30}\b")
_KEY_PATTERNS = [
    ("anthropic_api_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai_api_key", re.compile(r"\bsk-(?!ant-)(?:proj-|svcacct-|admin-)?[A-Za-z0-9_\-]{20,}")),
    ("groq_api_key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{20,}")),
]
_SPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class DlpFinding:
    kind: str
    field: str
    detail: str = ""


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _iban_ok(candidate: str) -> bool:
    s = candidate.replace(" ", "")
    if not 15 <= len(s) <= 34:
        return False
    rearranged = s[4:] + s[:4]
    try:
        number = int("".join(str(int(c, 36)) for c in rearranged))
    except ValueError:
        return False
    return number % 97 == 1


def iter_strings(obj: Any, path: str = "") -> Iterator[tuple[str, str]]:
    if isinstance(obj, str):
        yield path or "(value)", obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from iter_strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from iter_strings(v, f"{path}[{i}]")
    elif obj is not None and not isinstance(obj, bool):
        yield path or "(value)", str(obj)


def _norm(text: str) -> str:
    return _SPACE_RE.sub(" ", text).strip().casefold()


def scan(
    args: Any,
    vault: SecretVault | None = None,
    untrusted: Sequence[str] = (),
    window: int = UNTRUSTED_WINDOW,
    tokens: Sequence[str] = (),
) -> list[DlpFinding]:
    findings: list[DlpFinding] = []
    untrusted_norm = [_norm(t) for t in untrusted if t and len(t.strip()) >= window]
    for field, value in iter_strings(args):
        for m in _CARD_RE.finditer(value):
            digits = re.sub(r"\D", "", m.group())
            if 13 <= len(digits) <= 19 and _luhn_ok(digits):
                findings.append(DlpFinding("card_number", field))
        for m in _IBAN_RE.finditer(value):
            if _iban_ok(m.group()):
                findings.append(DlpFinding("iban", field))
        for kind, rx in _KEY_PATTERNS:
            if rx.search(value):
                findings.append(DlpFinding(kind, field))
        if vault is not None:
            for label in vault.find(value):
                findings.append(DlpFinding("known_secret", field, label))
        if untrusted_norm:
            v = _norm(value)
            if len(v) >= window and any(
                v[i : i + window] in u for u in untrusted_norm for i in range(len(v) - window + 1)
            ):
                findings.append(
                    DlpFinding("untrusted_text", field, "verbatim text from a document")
                )
        for token in tokens:
            if re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])", value):
                findings.append(
                    DlpFinding("untrusted_token", field, "a code from hidden or flagged text")
                )
                break
    return findings
