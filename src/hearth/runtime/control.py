"""The control log: every kill and every resume, hash-chained like a run trace.

Each record says who, why and when. A kill also records what it stopped: the runs
that were in progress, the approvals it voided, and the last ten actions Hearth took
before it (read from the run traces, so a kill from another terminal sees them too).
`hearth audit verify` checks this chain with the run traces.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hearth.audit.chain import Anchor, AuditWriter, read_events
from hearth.clock import iso, utcnow

CONTROL_FILE = "control.jsonl"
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
