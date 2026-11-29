"""Secret vault: values that must never appear in a trace or leave the machine.

The vault redacts them from everything written to the audit trail, and the DLP
check uses it to block them from outbound tool calls. Matching for DLP ignores
case, spaces and hyphens, so "AB-12 cd" and "ab12CD" count as the same secret.
"""

from __future__ import annotations

import re
from typing import Any

MIN_SECRET_LEN = 4
_COMPACT_RE = re.compile(r"[\s\-_.]+")
# Account ids model providers put in their error messages ("... in organization
# org_01abc..."): an account identifier, not needed in a trace that may be shared.
PROVIDER_ACCOUNT_ID = re.compile(r"\b(?:org|proj)_[A-Za-z0-9]{8,}\b")


def _compact(text: str) -> str:
    return _COMPACT_RE.sub("", text).casefold()


class SecretVault:
    def __init__(self) -> None:
        self._labels: dict[str, str] = {}

    def add(self, value: str | None, label: str) -> bool:
        if not value:
            return False
        value = value.strip()
        if len(value) < MIN_SECRET_LEN:
            return False
        self._labels[value] = label
        return True

    def child(self) -> SecretVault:
        """A copy for one run: it inherits global secrets and can add its own."""
        vault = SecretVault()
        vault._labels = dict(self._labels)
        return vault

    def __len__(self) -> int:
        return len(self._labels)

    def labels(self) -> list[str]:
        return sorted(set(self._labels.values()))

    def find(self, text: str) -> list[str]:
        """Labels of every secret that text contains (case, spaces and hyphens ignored)."""
        if not text:
            return []
        compact = _compact(text)
        hits = []
        for value, label in self._labels.items():
            key = _compact(value)
            if key and key in compact:
                hits.append(label)
        return sorted(set(hits))

    def redact(self, obj: Any) -> Any:
        """Return obj with every secret replaced by [REDACTED:label], and model-provider
        account ids (which providers put in their error messages) removed. Works on
        JSON-like data."""
        if isinstance(obj, str):
            return self._redact_str(obj)
        if isinstance(obj, dict):
            return {k: self.redact(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self.redact(v) for v in obj]
        return obj

    def _redact_str(self, text: str) -> str:
        text = PROVIDER_ACCOUNT_ID.sub("[REDACTED:provider_account_id]", text)
        for value in sorted(self._labels, key=len, reverse=True):
            label = self._labels[value]
            text = re.sub(re.escape(value), f"[REDACTED:{label}]", text, flags=re.IGNORECASE)
        return text
