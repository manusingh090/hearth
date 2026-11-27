"""Append-only, hash-chained JSONL audit trail: one file per run.

Each line is one event. Its hash covers every field plus the previous line's
hash, so editing, deleting or reordering any line breaks verification from that
point on. Writes are flushed and fsynced: if the audit cannot be written, the
caller gets an exception and must not act.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hearth.jsonutil import canonical_json, sha256_hex

GENESIS = "0" * 64
FORMAT_VERSION = 1


class AuditError(RuntimeError):
    pass


def _hash_record(body: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(body))


class AuditWriter:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        if self.path.exists() and self.path.stat().st_size > 0:
            report = verify_file(self.path)
            if not report.ok:
                raise AuditError(f"refusing to append to a broken chain: {report.error}")
            self._seq = report.events
            self._prev = report.last_hash

    @property
    def seq(self) -> int:
        return self._seq

    def append(self, record: dict[str, Any]) -> dict[str, Any]:
        """Write one event. record holds ts, run_id, type, actor and data."""
        with self._lock:
            body = {
                **record,
                "v": FORMAT_VERSION,
                "seq": self._seq + 1,
                "prev_hash": self._prev,
            }
            digest = _hash_record(body)
            line = canonical_json({**body, "hash": digest})
            try:
                with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:
                raise AuditError(f"cannot write audit trail {self.path}: {exc}") from exc
            self._seq += 1
            self._prev = digest
            return {**body, "hash": digest}


@dataclass(frozen=True)
class VerifyReport:
    path: Path
    ok: bool
    events: int
    last_hash: str
    error: str | None = None
    bad_line: int | None = None


def verify_file(path: Path) -> VerifyReport:
    prev = GENESIS
    count = 0
    run_id = None
    with Path(path).open(encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            if not line.strip():
                return VerifyReport(path, False, count, prev, "blank line in trail", line_no)
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                return VerifyReport(path, False, count, prev, f"not JSON: {exc.msg}", line_no)
            stored = record.pop("hash", None)
            if record.get("seq") != count + 1:
                msg = f"sequence gap: expected {count + 1}, found {record.get('seq')}"
                return VerifyReport(path, False, count, prev, msg, line_no)
            if record.get("prev_hash") != prev:
                return VerifyReport(
                    path, False, count, prev, "chain broken: prev_hash mismatch", line_no
                )
            if stored != _hash_record(record):
                return VerifyReport(
                    path, False, count, prev, "event altered: hash mismatch", line_no
                )
            if run_id is None:
                run_id = record.get("run_id")
            elif record.get("run_id") != run_id:
                return VerifyReport(path, False, count, prev, "mixed run ids in one trail", line_no)
            prev = stored
            count += 1
    return VerifyReport(path, True, count, prev)


def read_events(path: Path) -> list[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
