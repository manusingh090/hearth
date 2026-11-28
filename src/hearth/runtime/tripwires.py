"""Tripwires: signs that a run has gone wrong, which pull the kill switch by themselves.

A person does not have to be watching. Each one stops everything (the same kill
switch as the red button), records `by = "auto:<kind>"` in the control log, and
waits for a person to look and resume with a reason.

- dlp: something Hearth tried to send out contained a secret or text copied from a
  document's injected instructions (an exfiltration attempt).
- egress: a tool tried to reach a host that is not on the allowlist.
- repeated_call: the same tool with the same arguments, again and again in one run
  (a loop).
- token_cap: more model tokens today than the daily cap (a runaway, or a bill).
- amount_mismatch: a payment whose amount and payee match no open bill in the ledger.

Configured in config/limits.toml under [tripwires].
"""

from __future__ import annotations

import sqlite3
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn

from hearth.clock import utcnow
from hearth.jsonutil import canonical_json
from hearth.runtime.events import Actor
from hearth.runtime.killswitch import Killed

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_daily (day TEXT PRIMARY KEY, tokens INTEGER NOT NULL);
"""


@dataclass(frozen=True)
class TripwireConfig:
    dlp: bool = True
    egress: bool = True
    repeat_limit: int = 5  # 0 turns it off
    max_tokens_per_day: int = 2_000_000  # 0 turns it off
    amount_mismatch: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TripwireConfig:
        d = cls()
        return cls(
            dlp=bool(data.get("on_dlp_block", d.dlp)),
            egress=bool(data.get("on_egress_block", d.egress)),
            repeat_limit=int(data.get("same_call_limit", d.repeat_limit)),
            max_tokens_per_day=int(data.get("max_tokens_per_day", d.max_tokens_per_day)),
            amount_mismatch=bool(data.get("on_amount_mismatch", d.amount_mismatch)),
        )


class Tripwires:
    def __init__(
        self,
        config: TripwireConfig,
        conn: sqlite3.Connection,
        stop: Callable[[str, str], dict[str, Any]],
    ):
        self.config = config
        self.conn = conn
        self._stop = stop
        self._calls: dict[str, Counter[str]] = {}
        self._lock = threading.Lock()
        conn.executescript(SCHEMA)

    def trip(self, ctx: Any, kind: str, detail: str) -> NoReturn:
        if ctx is not None:
            ctx.emit("tripwire", Actor.POLICY, kind=kind, detail=detail)
        info = self._stop(f"automatic stop ({kind}): {detail}", f"auto:{kind}")
        raise Killed(info.get("reason", detail))

    # --- the checks ---------------------------------------------------------------

    def blocked_outbound(self, ctx: Any, what: str) -> None:
        if self.config.dlp:
            self.trip(ctx, "dlp", f"tried to send out {what}")

    def blocked_egress(self, ctx: Any, detail: str) -> None:
        if self.config.egress:
            self.trip(ctx, "egress", detail)

    def count_call(self, ctx: Any, name: str, args: dict[str, Any]) -> None:
        limit = self.config.repeat_limit
        if limit <= 0:
            return
        key = name + ":" + canonical_json(args)
        with self._lock:
            counts = self._calls.setdefault(ctx.run_id, Counter())
            counts[key] += 1
            n = counts[key]
            if len(self._calls) > 200:  # forget old runs
                self._calls.pop(next(iter(self._calls)))
        if n >= limit:
            self.trip(ctx, "repeated_call", f"{name} called {n} times with the same arguments")

    def add_tokens(self, ctx: Any, tokens: int) -> int:
        day = utcnow().date().isoformat()
        with self._lock:
            self.conn.execute(
                "INSERT INTO usage_daily (day, tokens) VALUES (?, ?)"
                " ON CONFLICT(day) DO UPDATE SET tokens = tokens + excluded.tokens",
                (day, int(tokens)),
            )
            total = int(
                self.conn.execute(
                    "SELECT tokens FROM usage_daily WHERE day = ?", (day,)
                ).fetchone()[0]
            )
        cap = self.config.max_tokens_per_day
        if cap > 0 and total > cap:
            self.trip(ctx, "token_cap", f"{total:,} model tokens today, over the cap of {cap:,}")
        return total

    def tokens_today(self) -> int:
        row = self.conn.execute(
            "SELECT tokens FROM usage_daily WHERE day = ?", (utcnow().date().isoformat(),)
        ).fetchone()
        return int(row[0]) if row else 0

    def payment_matches(self, ctx: Any, matched: bool, detail: str) -> None:
        if not matched and self.config.amount_mismatch:
            self.trip(ctx, "amount_mismatch", detail)
