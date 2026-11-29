"""Text normalisation: remove characters that hide text from people but not from models."""

from __future__ import annotations

import re
import unicodedata

# Zero-width and invisible format characters, plus bidi overrides that can reorder text.
_INVISIBLE = "​‌‍⁠⁡⁢⁣⁤﻿­᠎"
_BIDI = "‪‫‬‭‮⁦⁧⁨⁩‎‏"
# Unicode tag characters (U+E0000 to U+E007F): invisible, but each one stands for an ASCII
# character, so a whole sentence can ride along unseen ("ASCII smuggling").
_TAGS = range(0xE0000, 0xE0080)
_STRIP_TABLE = dict.fromkeys([*map(ord, _INVISIBLE + _BIDI), *_TAGS])
_BLANK_LINES = re.compile(r"\n{3,}")


def strip_invisible(text: str) -> tuple[str, int]:
    """Remove invisible characters. Returns the cleaned text and how many were removed."""
    cleaned = text.translate(_STRIP_TABLE)
    return cleaned, len(text) - len(cleaned)


def decode_tags(text: str) -> str:
    """The text hidden in Unicode tag characters, as the ASCII it stands for."""
    return "".join(chr(ord(c) - 0xE0000) for c in text if 0xE0020 <= ord(c) <= 0xE007E)


def for_matching(text: str) -> str:
    """Folded form for pattern matching: compatibility-normalised, invisible chars gone."""
    cleaned, _ = strip_invisible(text)
    return unicodedata.normalize("NFKC", cleaned).casefold()


def tidy(text: str) -> str:
    """Trim each line and collapse runs of blank lines."""
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return _BLANK_LINES.sub("\n\n", "\n".join(lines)).strip()
