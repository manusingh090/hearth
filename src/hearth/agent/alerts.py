"""Alerts: tell the household, outside Hearth, when something needs them urgently.

Raised by code when Hearth stops itself (a tripwire), when the model is down and a
document had to be paused, and when the spending limit pauses the standing rules.
Each alert is written once (keyed), kept in the ledger, shown on the dashboard, and in
real and trial mode emailed to the household's own address. That email reaches a phone
like any other; there is no separate push service.

The alert email goes out even while the kill switch is engaged: it only ever goes to the
household itself, is written by code (never the model), passes the same leak check, and
counts against the daily email cap. Nothing else is sent while stopped.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from hearth.clock import iso, new_id, utcnow
from hearth.policy import dlp

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY, key TEXT UNIQUE NOT NULL, at TEXT NOT NULL, subject TEXT NOT NULL,
    body TEXT NOT NULL, status TEXT NOT NULL, sent_at TEXT, error TEXT
);
"""


def raise_alert(hearth: Hearth, key: str, subject: str, body: str) -> bool:
    """Record an alert once per key. Returns False if it was already raised."""
    conn = hearth.services.conn
    conn.executescript(SCHEMA)
    cur = conn.execute(
        "INSERT OR IGNORE INTO alerts (id, key, at, subject, body, status)"
        " VALUES (?, ?, ?, ?, ?, 'new')",
        (new_id("alr"), key, iso(utcnow()), subject[:150], body[:2000]),
    )
    return cur.rowcount == 1


def recent(hearth: Hearth, limit: int = 10) -> list[dict[str, Any]]:
    conn = hearth.services.conn
    conn.executescript(SCHEMA)
    rows = conn.execute(
        "SELECT id, at, subject, body, status, sent_at, error FROM alerts ORDER BY at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


async def send_alerts(hearth: Hearth) -> int:
    """Email new alerts to the household (real and trial mode). In the sandbox they stay
    on the dashboard. Returns how many were emailed."""
    conn = hearth.services.conn
    conn.executescript(SCHEMA)
    rows = conn.execute("SELECT id, subject, body FROM alerts WHERE status = 'new'").fetchall()
    mailer = hearth.alert_mailer
    sent = 0
    for aid, subject, body in rows:
        if mailer is None or not mailer.household_address:
            conn.execute("UPDATE alerts SET status = 'on dashboard' WHERE id = ?", (aid,))
            continue
        found = dlp.scan({"subject": subject, "body": body}, hearth.services.vault, [])
        if found:
            conn.execute(
                "UPDATE alerts SET status = 'blocked', error = ? WHERE id = ?",
                ("contains " + ", ".join(sorted({f.kind for f in found})), aid),
            )
            continue
        try:
            await mailer.send(mailer.household_address, subject, body, key=f"alert:{aid}")
        except Exception as exc:  # the alert stays on the dashboard either way
            conn.execute(
                "UPDATE alerts SET status = 'failed', error = ? WHERE id = ?",
                (f"{type(exc).__name__}: {exc}"[:200], aid),
            )
            continue
        conn.execute(
            "UPDATE alerts SET status = 'emailed', sent_at = ? WHERE id = ?", (iso(utcnow()), aid)
        )
        sent += 1
    return sent


def on_kill(hearth: Hearth, info: dict[str, Any]) -> None:
    """Kill switch listener: Hearth stopping itself is always worth an alert."""
    by = str(info.get("by", ""))
    if not by.startswith("auto:"):
        return
    raise_alert(
        hearth,
        f"kill:{info.get('ts')}",
        "Hearth stopped itself",
        f"Hearth pulled its own kill switch at {info.get('ts')}: {info.get('reason')}.\n\n"
        "Everything is stopped: nothing is paid, sent or read until you resume. Open approvals"
        " were voided and standing rules paused. Look at the dashboard (Safety & audit shows"
        ' what happened), then resume with a reason: hearth resume --reason "...".',
    )
