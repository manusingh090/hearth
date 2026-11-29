"""The undo window (autonomy level L1): an email to a supplier sends itself later, unless
you stop it.

Opt-in per action in config/autonomy.toml (`outbox_send = "L1"`). When Hearth prepares
the email it still creates the normal approval, and says when it will send: "sending at
14:30 unless you deny it". Until then you can read it and deny it (the Cancel). At that
time, if the approval is still pending, Hearth approves it itself, marked
"undo-window", and sends it through the usual path: policy engine, recipient allowlist,
DLP, kill switch, audit. The kill switch voids pending approvals, so it empties the
queue too.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from hearth.clock import iso, parse_iso, utcnow
from hearth.policy.approvals import ApprovalError

if TYPE_CHECKING:
    from hearth.agent.runner import Hearth

UNDO_MINUTES = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS undo_queue (
    approval_id TEXT PRIMARY KEY, run_id TEXT, send_at TEXT NOT NULL, status TEXT NOT NULL,
    done_at TEXT
);
"""


def schedule(conn: Any, approval_id: str, run_id: str, now: datetime | None = None) -> datetime:
    conn.executescript(SCHEMA)
    when = (now or utcnow()) + timedelta(minutes=UNDO_MINUTES)
    conn.execute(
        "INSERT OR REPLACE INTO undo_queue (approval_id, run_id, send_at, status)"
        " VALUES (?, ?, ?, 'waiting')",
        (approval_id, run_id, iso(when)),
    )
    return when


def queued(conn: Any) -> dict[str, str]:
    """Waiting approvals and when each sends itself."""
    conn.executescript(SCHEMA)
    rows = conn.execute("SELECT approval_id, send_at FROM undo_queue WHERE status = 'waiting'")
    return {r[0]: r[1] for r in rows}


async def send_due(hearth: Hearth, now: datetime | None = None) -> list[dict[str, Any]]:
    """Send what is due and was not denied. Anything no longer pending leaves the queue."""
    from hearth.agent.actions import execute_approval

    svc, now = hearth.services, now or utcnow()
    if svc.kill.engaged():
        return []
    conn = svc.conn
    conn.executescript(SCHEMA)
    out = []
    for aid, send_at in queued(conn).items():
        approval = svc.approvals.get(aid)
        if approval.status != "pending":
            conn.execute(
                "UPDATE undo_queue SET status = ?, done_at = ? WHERE approval_id = ?",
                (f"dropped:{approval.status}", iso(now), aid),
            )
            continue
        if parse_iso(send_at) > now:
            continue
        try:
            svc.approvals.approve(aid, by="undo-window")
        except ApprovalError:
            continue
        result = await execute_approval(hearth, aid)
        conn.execute(
            "UPDATE undo_queue SET status = ?, done_at = ? WHERE approval_id = ?",
            ("sent" if result["ok"] else "failed", iso(now), aid),
        )
        out.append(result)
    return out


def undo_gate(hearth: Hearth, ctx: Any) -> tuple[bool, str]:
    """May this email wait out the undo window, or must a person approve it?

    Yes when the text was written by code (a follow-up's chase), or when the document it
    answers passed the provenance gate and Hearth's checks found nothing wrong, and, for an
    email, your own mail server vouched for where it came from (real and trial mode). In
    the sandbox an email is just a file in the inbox, so it never qualifies. Anything else
    is asked for, every time, as at L3."""
    from hearth.agent.autopilot import SCHEMA as PROVENANCE
    from hearth.agent.followup import FollowUp

    analysis = ctx.artifacts.get("analysis")
    if isinstance(analysis, FollowUp):
        return True, "written by Hearth's code (a follow-up)"
    conn = hearth.services.conn
    conn.executescript(PROVENANCE)
    row = conn.execute("SELECT ok, reasons, source FROM provenance WHERE run_id = ?", (ctx.run_id,))
    found = row.fetchone()
    if found is None or not found[0]:
        why = (found[1] if found else "") or "not checked"
        return False, f"where the document came from is not certain ({why})"
    if found[2] == "email":
        return False, (
            "an email your own mail server did not vouch for (no checked"
            " Authentication-Results): a person approves"
        )
    problems = [
        f.message
        for f in getattr(analysis, "findings", [])
        if getattr(f, "severity", "info") in ("warn", "error", "high")
    ]
    if problems:
        return False, "Hearth's checks found: " + "; ".join(problems[:3])
    return True, "the document's origin and figures checked out"
