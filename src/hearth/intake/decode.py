"""Bytes to text, without trusting what the document says its encoding is."""

from __future__ import annotations

import codecs
import re

import charset_normalizer

from hearth.intake.types import Decoded

_DECLARED_RE = re.compile(rb"charset\s*=\s*[\"']?([A-Za-z0-9_\-:.]+)", re.IGNORECASE)


def _canonical(name: str) -> str | None:
    try:
        return codecs.lookup(name).name
    except LookupError:
        return None


def declared_charset(raw: bytes) -> str | None:
    m = _DECLARED_RE.search(raw[:4096])
    return m.group(1).decode("ascii", "replace").lower() if m else None


def decode_bytes(raw: bytes, declared: str | None = None) -> Decoded:
    declared = declared or declared_charset(raw)
    notes: list[str] = []

    if raw.startswith(codecs.BOM_UTF8):
        text, encoding = raw[len(codecs.BOM_UTF8) :].decode("utf-8", errors="replace"), "utf-8"
    else:
        try:
            text, encoding = raw.decode("utf-8"), "utf-8"
        except UnicodeDecodeError:
            notes.append("bytes are not valid UTF-8")
            matches = charset_normalizer.from_bytes(raw)
            # Short Western text is ambiguous between many single-byte code pages. When
            # windows-1252 is a plausible candidate, prefer it, as browsers do (WHATWG
            # maps latin-1 labels to it). Otherwise take the detector's best guess.
            best = next((m for m in matches if m.encoding == "cp1252"), None) or matches.best()
            if best is not None:
                text, encoding = str(best), best.encoding
            else:
                text, encoding = raw.decode("cp1252", errors="replace"), "cp1252"
                notes.append("encoding could not be detected; decoded as cp1252 with replacements")

    suspect = False
    if declared:
        want = _canonical(declared)
        if want is None:
            suspect = True
            notes.append(f"declares unknown charset {declared!r}")
        elif not raw.isascii() and want != _canonical(encoding):
            suspect = True
            notes.append(f"declares {declared} but decodes as {encoding}")
    if "�" in text:
        suspect = True
        notes.append("contains replacement characters: some bytes could not be decoded")
    return Decoded(
        text=text, encoding=encoding, declared=declared, suspect=suspect, notes=tuple(notes)
    )
