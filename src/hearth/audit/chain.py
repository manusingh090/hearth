"""Append-only, hash-chained, sealed JSONL audit trail: one file per run.

Each line is one event, with three protections:

1. **A hash chain.** Each line's SHA-256 covers every field and the previous line's
   hash, so editing, deleting or reordering a line breaks the chain from that point.
   Anyone can check it, with no secret: it catches accidents and careless edits.
2. **A seal.** Each line also carries an HMAC-SHA256 made with a key derived from the
   household's approval secret (`.env`). Someone who rewrites a trail and recomputes
   every hash cannot recompute the seals without that secret.
3. **An anchor.** After each line, the trail's event count and last hash are recorded
   in Hearth's database. A trail cut short, or replaced wholesale, no longer matches.

A finished run's trail must also end with its `run_finished` event, so a trail cut
short is caught even where the database is not available.

`verify_file` reports which of these it could check. A trail made by another Hearth
(the committed evidence, made in throwaway clones whose secrets are gone) can only have
its chain and its ending checked; it says so rather than claiming more.

Writes are flushed and fsynced: if the audit cannot be written, the caller gets an
exception and must not act.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hearth.jsonutil import canonical_json, sha256_hex

GENESIS = "0" * 64
FORMAT_VERSION = 2  # 1: hash chain only; 2: hash chain and seal

Anchor = Callable[[str, int, str], None]  # (trail name, events so far, last hash)


class AuditError(RuntimeError):
    pass


def audit_key(secret: str | None) -> bytes | None:
    """The sealing key, derived from the approval secret (never the secret itself)."""
    if not secret:
        return None
    return hmac.new(secret.encode(), b"hearth-audit-seal-v2", hashlib.sha256).digest()


def _hash_record(body: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(body))


def _seal(key: bytes, sealed: dict[str, Any]) -> str:
    return hmac.new(key, canonical_json(sealed).encode(), hashlib.sha256).hexdigest()


class AuditWriter:
    def __init__(self, path: Path, key: bytes | None = None, anchor: Anchor | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._key = key
        self._anchor = anchor
        self._lock = threading.Lock()
        self._seq = 0
        self._prev = GENESIS
        if self.path.exists() and self.path.stat().st_size > 0:
            report = verify_file(self.path, key=key)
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
                "v": FORMAT_VERSION if self._key else 1,
                "seq": self._seq + 1,
                "prev_hash": self._prev,
            }
            digest = _hash_record(body)
            stored = {**body, "hash": digest}
            if self._key is not None:
                stored["mac"] = _seal(self._key, stored)
            line = canonical_json(stored)
            try:
                with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:
                raise AuditError(f"cannot write audit trail {self.path}: {exc}") from exc
            self._seq += 1
            self._prev = digest
            if self._anchor is not None:
                self._anchor(self.path.name, self._seq, digest)
            return stored


@dataclass(frozen=True)
class VerifyReport:
    path: Path
    ok: bool
    events: int
    last_hash: str
    error: str | None = None
    bad_line: int | None = None
    # "verified" (every line's seal checked), "not checked" (sealed, but no key for it
    # here), "unsealed" (written before seals, or without a secret)
    seal: str = "unsealed"
    anchored: bool = False  # the count and last hash matched Hearth's database
    last_type: str | None = None
    signed: bool = False  # matched the repository's signed manifest (audit/manifest.py)


def verify_file(
    path: Path,
    key: bytes | None = None,
    expected: tuple[int, str] | None = None,
    require_end: bool = False,
) -> VerifyReport:
    """Check a trail. `key` checks the seals; `expected` is the database's (events, last
    hash) for this trail; `require_end` demands a final run_finished event."""
    prev = GENESIS
    count = 0
    run_id = None
    sealed_lines = 0
    last_type = None

    def fail(msg: str, line_no: int | None) -> VerifyReport:
        return VerifyReport(path, False, count, prev, msg, line_no, last_type=last_type)

    with Path(path).open(encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            if not line.strip():
                return fail("blank line in trail", line_no)
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                return fail(f"not JSON: {exc.msg}", line_no)
            mac = record.pop("mac", None)
            if mac is not None and key is not None:
                if not hmac.compare_digest(mac, _seal(key, record)):
                    return fail("seal broken: this line was not written by this Hearth", line_no)
            if mac is not None:
                sealed_lines += 1
            stored = record.pop("hash", None)
            if record.get("seq") != count + 1:
                return fail(
                    f"sequence gap: expected {count + 1}, found {record.get('seq')}", line_no
                )
            if record.get("prev_hash") != prev:
                return fail("chain broken: prev_hash mismatch", line_no)
            if stored != _hash_record(record):
                return fail("event altered: hash mismatch", line_no)
            if run_id is None:
                run_id = record.get("run_id")
            elif record.get("run_id") != run_id:
                return fail("mixed run ids in one trail", line_no)
            prev = stored
            count += 1
            last_type = record.get("type")

    if sealed_lines and sealed_lines != count:
        return fail(f"only {sealed_lines} of {count} lines are sealed", None)
    seal = "unsealed" if not sealed_lines else ("verified" if key is not None else "not checked")
    if expected is not None:
        events, head = expected
        if count != events:
            return fail(
                f"the database recorded {events} events for this trail, the file has {count}"
                + (" (cut short?)" if count < events else ""),
                None,
            )
        if prev != head:
            return fail("the last event differs from the one the database recorded", None)
    if require_end and count and last_type != "run_finished":
        return fail(f"ends with {last_type}, not run_finished: cut short?", None)
    return VerifyReport(
        path, True, count, prev, seal=seal, anchored=expected is not None, last_type=last_type
    )


def read_events(path: Path) -> list[dict[str, Any]]:
    with Path(path).open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]
