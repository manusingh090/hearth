"""Autonomy levels: how far Hearth may go on its own, per action.

config/autonomy.toml sets a level for each action that leaves Hearth (an email, a
payment, a switch). Reading, recording and reminders stay inside Hearth and are not
listed: Hearth always does those itself.

    L0  Hearth does it; nothing to approve.
    L1  Hearth does it after an undo window: it tells you first and waits, and you
        can cancel. Only for actions that can wait safely (email).
    L2  Hearth does it on its own only when a standing rule you made covers it
        (policy/rules.py); otherwise it asks you.
    L3  Hearth asks you every time.

Anything not listed is L3. Code sets a floor per action that the file cannot go
below: a payment or a switch is never below L2, a supplier email never below L1.
The hard payment caps (config/limits.toml) apply at every level.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LEVELS = ("L0", "L1", "L2", "L3")
MEANING = {
    "L0": "Hearth does it",
    "L1": "Hearth does it after an undo window you can cancel",
    "L2": "Hearth does it only under a standing rule you made; otherwise asks",
    "L3": "Hearth asks you every time",
}
FLOOR = {
    "bank_pay_bill": "L2",
    "portal_confirm_switch": "L2",
    "outbox_send": "L1",
}
DEFAULT = "L3"
WHAT = {
    "bank_pay_bill": "Pay a bill",
    "portal_confirm_switch": "Confirm a supplier switch",
    "outbox_send": "Email a supplier",
    "portal_prepare_switch": "Get a switch quote ready",
    "notify_household": "Email the household itself",
}


def _rank(level: str) -> int:
    return LEVELS.index(level)


@dataclass
class Autonomy:
    levels: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path) -> Autonomy:
        if not Path(path).exists():
            return cls()
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        levels, problems = {}, []
        for tool, raw in (data.get("actions") or {}).items():
            level = str(raw).strip().upper()
            if level not in LEVELS:
                problems.append(f"{tool}: unknown level {raw!r}; using {DEFAULT}")
                level = DEFAULT
            floor = FLOOR.get(tool)
            if floor and _rank(level) < _rank(floor):
                problems.append(f"{tool}: {level} is below the floor; using {floor}")
                level = floor
            levels[tool] = level
        return cls(levels, problems)

    def level(self, tool: str) -> str:
        return self.levels.get(tool, DEFAULT)

    def allows_rules(self, tool: str) -> bool:
        """A standing rule may approve this action (L2 or lower)."""
        return _rank(self.level(tool)) <= _rank("L2")

    def undo_window(self, tool: str) -> bool:
        return self.level(tool) == "L1"

    def describe(self) -> list[dict[str, Any]]:
        tools = sorted(set(self.levels) | set(FLOOR))
        return [
            {
                "tool": t,
                "what": WHAT.get(t, t),
                "level": self.level(t),
                "meaning": MEANING[self.level(t)],
                "floor": FLOOR.get(t),
            }
            for t in tools
        ]
