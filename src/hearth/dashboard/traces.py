"""Reading the run traces for the dashboard: following them live, and per-run figures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hearth.audit.chain import read_events

# What counts as a step Hearth took: reading, extracting, checking the figures, each
# model call, each tool call, the self-check, and starting a follow-up on its own.
STEP_TYPES = {
    "intake_finished",
    "extraction_finished",
    "validation_finished",
    "llm_call_finished",
    "tool_call_finished",
    "verify_finished",
    "follow_up_started",
}


class Tail:
    """Follows every trace file and yields new events as they are appended."""

    def __init__(self, traces: Path):
        self.traces = traces
        self.offsets: dict[Path, int] = {}
        for p in traces.glob("*.jsonl"):
            self.offsets[p] = p.stat().st_size

    def poll(self) -> list[dict[str, Any]]:
        out = []
        for p in sorted(self.traces.glob("*.jsonl")):
            size = p.stat().st_size
            start = self.offsets.get(p, 0)
            if size <= start:
                continue
            with p.open("rb") as fh:
                fh.seek(start)
                chunk = fh.read(size - start)
            text = chunk.decode("utf-8", errors="replace")
            complete, _, rest = text.rpartition("\n")
            self.offsets[p] = size - len(rest.encode("utf-8"))
            for line in complete.splitlines():
                if line.strip():
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue
        return out


def trace_stats(path: Path, cache: dict[str, Any]) -> dict[str, Any]:
    """Steps, human steps, tokens and cost of one run, cached until its trace grows."""
    size = path.stat().st_size
    hit = cache.get(path.name)
    if hit and hit[0] == size:
        return hit[1]
    out: dict[str, Any] = {
        "steps": 0,
        "human": 0,
        "tokens": 0,
        "cost": 0.0,
        "day": None,
        "status": None,
    }
    for e in read_events(path):
        t, d = e["type"], e.get("data", {})
        if t == "run_started":
            out["day"] = (e.get("ts") or "")[:10]
        elif t == "run_finished":
            out["status"] = d.get("status")
        if t in STEP_TYPES:
            out["steps"] += 1
        if e.get("actor") == "human":
            out["human"] += 1
        if t == "llm_call_finished":
            u = d.get("usage") or {}
            out["tokens"] += int(u.get("input_tokens", 0)) + int(u.get("output_tokens", 0))
            out["cost"] = d.get("cost_total_usd", out["cost"])
    cache[path.name] = (size, out)
    return out
