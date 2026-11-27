"""CSV parsed one physical line at a time, so one broken row cannot swallow the rest.

Structural problems only (quoting, delimiter, field count): a row with any of
them is quarantined with its reasons, never guessed at. What the fields mean
(dates, amounts, duplicates, totals) is checked later, in validate/.
Limit: a legitimate quoted field containing a line break is quarantined too.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field

_DELIMITERS = {",": "comma", ";": "semicolon", "\t": "tab", "|": "pipe"}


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
    for line_no, line in numbered[1:]:
        problems: list[str] = []
        fields: list[str] | None
        try:
            fields = _split(line, delimiter)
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
