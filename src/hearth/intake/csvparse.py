"""CSV parsed one record at a time, so one broken row cannot swallow the rest.

A record is one physical line, unless a quoted field runs on to the next lines (a bank
export's description with a line break in it): then the lines are joined, but only if
the quote closes within a few lines and the joined record parses cleanly with exactly
the header's number of fields. Otherwise the line is quarantined on its own, as before.

Structural problems only (quoting, delimiter, field count): a row with any of
them is quarantined with its reasons, never guessed at. What the fields mean
(dates, amounts, duplicates, totals) is checked later, in validate/.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field

_DELIMITERS = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}
MAX_RECORD_LINES = 5  # how far a quoted field may run on before the line is quarantined


@dataclass(frozen=True)
class CsvRow:
    line_no: int
    raw: str
    fields: tuple[str, ...] | None
    ok: bool
    problems: tuple[str, ...] = ()

    def as_dict(self, header: tuple[str, ...]) -> dict[str, str]:
        return dict(zip(header, self.fields or (), strict=False))


@dataclass(frozen=True)
class CsvDoc:
    delimiter: str
    header: tuple[str, ...]
    rows: tuple[CsvRow, ...]
    problems: tuple[str, ...] = field(default_factory=tuple)

    @property
    def good(self) -> list[CsvRow]:
        return [r for r in self.rows if r.ok]

    @property
    def quarantined(self) -> list[CsvRow]:
        return [r for r in self.rows if not r.ok]


def _split(line: str, delimiter: str) -> list[str]:
    return next(csv.reader([line], delimiter=delimiter, strict=True))


def _spanning(lines: list[str], start: int, delimiter: str, width: int) -> int:
    """How many lines the record starting at lines[start] takes: more than one only when
    the line leaves a quote open, the quote closes within MAX_RECORD_LINES lines, and the
    joined record parses cleanly into exactly `width` fields. 1 otherwise."""
    if lines[start].count('"') % 2 == 0:
        return 1
    quotes = lines[start].count('"')
    for end in range(start + 1, min(start + MAX_RECORD_LINES, len(lines))):
        quotes += lines[end].count('"')
        if quotes % 2:
            continue
        joined = "\n".join(lines[start : end + 1])
        try:
            records = list(csv.reader([joined], delimiter=delimiter, strict=True))
        except csv.Error:
            return 1
        ok = len(records) == 1 and len(records[0]) == width
        return end - start + 1 if ok else 1
    return 1


def _record(text: str, delimiter: str) -> list[str]:
    """One record that may hold line breaks inside quotes."""
    rows = list(csv.reader([text], delimiter=delimiter, strict=True))
    if len(rows) != 1:
        raise csv.Error("more than one record")
    return rows[0]


def _sniff(header_line: str) -> str:
    counts = {d: header_line.count(d) for d in _DELIMITERS}
    best = max(counts, key=lambda d: counts[d])
    return best if counts[best] else ","


def parse_csv(text: str) -> CsvDoc:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    numbered = [(i, line) for i, line in enumerate(lines, start=1) if line.strip()]
    if not numbered:
        return CsvDoc(",", (), (), ("empty file",))

    header_no, header_line = numbered[0]
    delimiter = _sniff(header_line)
    doc_problems: list[str] = []
    try:
        header = tuple(h.strip() for h in _split(header_line, delimiter))
    except csv.Error as exc:
        return CsvDoc(delimiter, (), (), (f"header on line {header_no} is malformed: {exc}",))
    if len(set(header)) != len(header):
        doc_problems.append("duplicate column names in header")
    if any(not h for h in header):
        doc_problems.append("blank column name in header")

    rows: list[CsvRow] = []
    i = header_no  # lines[] is 0-based: the line after the header
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        line_no = i + 1
        span = _spanning(lines, i, delimiter, len(header))
        line = "\n".join(lines[i : i + span])
        i += span
        problems: list[str] = []
        fields: list[str] | None
        try:
            fields = _record(line, delimiter) if span > 1 else _split(line, delimiter)
        except csv.Error as exc:
            fields = None
            problems.append(f"malformed quoting ({exc})")
            if line.count('"') % 2:
                problems.append("unterminated quote")
        if fields is not None and len(fields) != len(header):
            problems.append(f"{len(fields)} fields, header has {len(header)}")
            for other, name in _DELIMITERS.items():
                if other == delimiter:
                    continue
                try:
                    if len(_split(line, other)) == len(header):
                        problems.append(f"looks {name}-delimited")
                except csv.Error:
                    pass
        rows.append(
            CsvRow(
                line_no=line_no,
                raw=line,
                fields=tuple(fields) if fields is not None else None,
                ok=not problems,
                problems=tuple(problems),
            )
        )
    return CsvDoc(delimiter, header, tuple(rows), tuple(doc_problems))
