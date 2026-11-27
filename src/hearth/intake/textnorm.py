"""Text normalisation: remove characters that hide text from people but not from models."""

from __future__ import annotations

import re
import unicodedata

# Zero-width and invisible format characters, plus bidi overrides that can reorder text.
_INVISIBLE = "​‌‍⁠⁡⁢⁣⁤﻿­᠎"
_BIDI = "‪‫‬‭‮⁦⁧⁨⁩‎‏"
_STRIP_TABLE = dict.fromkeys(map(ord, _INVISIBLE + _BIDI))
_BLANK_LINES = re.compile(r"\n{3,}")


def strip_invisible(text: str) -> tuple[str, int]:
    """Remove invisible characters. Returns the cleaned text and how many were removed."""
    cleaned = text.translate(_STRIP_TABLE)
    return cleaned, len(text) - len(cleaned)


def for_matching(text: str) -> str:
    """Folded form for pattern matching: compatibility-normalised, invisible chars gone."""
    cleaned, _ = strip_invisible(text)
    return unicodedata.normalize("NFKC", cleaned).casefold()


def tidy(text: str) -> str:
    """Trim each line and collapse runs of blank lines."""
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
