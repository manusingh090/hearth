"""The control log: every kill and every resume, hash-chained like a run trace.

Each record says who, why and when. A kill also records what it stopped: the runs
that were in progress, the approvals it voided, and the last ten actions Hearth took
before it (read from the run traces, so a kill from another terminal sees them too).
`hearth audit verify` checks this chain with the run traces.

Records: `kill_engaged` (by a person, a tripwire, or `file` for a KILL file made by
hand), `kill_file_removed` (the KILL file was deleted with no resume: put back, still
stopped) and `kill_cleared` (a person resumed, and why). The log is also what says
whether Hearth is stopped when the KILL file has gone missing (`open_kill`).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hearth.audit.chain import Anchor, AuditWriter, read_events
from hearth.clock import iso, utcnow

CONTROL_FILE = "control.jsonl"
STOP_TYPES = {"kill_engaged", "kill_file_removed"}
ACTION_TYPES = {
    "tool_call_started",
    "tool_call_finished",
    "tool_call_failed",
    "tool_call_cancelled",
    "approval_requested",
}


def control_path(settings: Any) -> Path:
    return Path(settings.state_dir) / CONTROL_FILE


def last_actions(traces_dir: Path, limit: int = 10) -> list[dict[str, Any]]:
    """The last `limit` actions across the most recent run traces."""
    files = sorted(Path(traces_dir).glob("*.jsonl"), key=lambda p: p.stat().st_mtime)[-5:]
    found = []
    for path in files:
        try:
            events = read_events(path)
        except (OSError, ValueError):
            continue
        for e in events:
            if e.get("type") in ACTION_TYPES:
                data = e.get("data") or {}
                found.append(
                    {
                        "ts": e.get("ts"),
                        "run_id": e.get("run_id"),
                        "event": e["type"],
                        "tool": data.get("tool"),
                    }
                )
    found.sort(key=lambda x: x["ts"] or "")
    return found[-limit:]


class ControlLog:
    def __init__(
        self,
        path: Path,
        traces_dir: Path,
        key: bytes | None = None,
        anchor: Anchor | None = None,
    ):
        self.path = Path(path)
        self.traces_dir = Path(traces_dir)
        self.key = key
        self.anchor = anchor

    def append(self, type: str, by: str, reason: str, **data: Any) -> dict[str, Any]:
        # A fresh writer each time: another process (the CLI, the dashboard) may have
        # added to the chain since, and the writer picks up its last hash.
        writer = AuditWriter(self.path, key=self.key, anchor=self.anchor)
        return writer.append(
            {
                "ts": iso(utcnow()),
                "run_id": None,
                "type": type,
                "actor": by,
                "data": {"by": by, "reason": reason, **data},
            }
        )

    def records(self) -> list[dict[str, Any]]:
        return read_events(self.path) if self.path.exists() else []

    def open_kill(self) -> dict[str, Any] | None:
        """The kill still in force by this log: the last kill record with no resume after
        it, or None. A last line still being written by another process is not read."""
        if not self.path.exists():
            return None
        lines = [x for x in self.path.read_text(encoding="utf-8").splitlines() if x.strip()]
        current = None
        for i, line in enumerate(lines):
            try:
                record = json.loads(line)
            except ValueError:
                if i == len(lines) - 1:
                    break  # being written right now
                raise
            if record.get("type") in STOP_TYPES:
                current = record
            elif record.get("type") == "kill_cleared":
                current = None
        return current


def kill_info(record: dict[str, Any]) -> dict[str, Any]:
    """The kill a stop record is about, in the KILL file's own shape."""
    d = record.get("data") or {}
    if record.get("type") == "kill_engaged":
        ts, reason, by = d.get("kill_ts"), d.get("reason"), d.get("by")
    else:
        ts, reason, by = d.get("kill_ts"), d.get("kill_reason"), d.get("kill_by")
    return {
        "ts": ts or record.get("ts"),
        "reason": reason or "kill switch engaged",
        "by": by or "unknown",
        "via": "hearth",
    }
