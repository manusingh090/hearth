"""What the dashboard shows, built from the runtime: the page state, the trends and the
control log. Pure functions; server.py serves them."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

from hearth.agent.alerts import recent as recent_alerts
from hearth.agent.autopilot import rule_suggestions
from hearth.agent.undo import queued
from hearth.app import Runtime
from hearth.audit.chain import read_events
from hearth.clock import utcnow
from hearth.config import Settings
from hearth.dashboard.traces import STEP_TYPES, trace_stats
from hearth.runtime.control import control_path
from hearth.runtime.services import Services


def trends_view(traces_dir: Path, cache: dict[str, Any], days: int = 14) -> dict[str, Any]:
    """Per day: runs, failures, human steps, model tokens and cost (from the traces)."""
    days = max(3, min(days, 60))
    today = utcnow().date()
    first = today - timedelta(days=days - 1)
    series = {
        (first + timedelta(days=i)).isoformat(): {
            "runs": 0,
            "failed": 0,
            "human": 0,
            "tokens": 0,
            "cost": 0.0,
            "steps": 0,
        }
        for i in range(days)
    }
    # From the trace files, not the database: they are the record, and they outlive
    # `hearth reset`.
    for path in traces_dir.glob("run_*.jsonl"):
        st = trace_stats(path, cache)
        day = series.get(st["day"] or "")
        if day is None:
            continue
        day["runs"] += 1
        if st["status"] in ("failed", "killed", "needs_human"):
            day["failed"] += 1
        day["human"] += st["human"]
        day["tokens"] += st["tokens"]
        day["cost"] += st["cost"]
        day["steps"] += st["steps"]
    return {"days": [{"day": k} | v for k, v in series.items()]}


def control_view(svc: Services, settings: Settings) -> dict[str, Any]:
    """Every kill and resume, newest first, with the chain check."""
    path = control_path(settings)
    if not path.exists():
        return {"ok": True, "events": []}
    check = svc.verify_trace(path)
    events = []
    kills = ("kill_engaged", "kill_file_removed", "control_log_missing", "kill_cleared")
    for e in reversed([x for x in read_events(path) if x.get("type") in kills][-30:]):
        d = e.get("data", {})
        events.append(
            {
                "type": e["type"],
                "ts": e["ts"],
                "by": d.get("by"),
                "reason": d.get("reason"),
                "runs": len(d.get("runs_in_progress") or []),
                "approvals": d.get("approvals_voided_count", len(d.get("approvals_voided") or [])),
                "rules": len(d.get("rules_paused") or []),
                "stopped_in_ms": d.get("stopped_in_ms"),
            }
        )
    return {"ok": check.ok, "count": check.events, "error": check.error, "events": events}


def state_view(
    runtime: Runtime,
    settings: Settings,
    *,
    model_ready: bool,
    model_note: str,
    busy_label: str | None,
    mail: dict[str, Any],
    health_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Everything the page shows, in one JSON object."""
    svc, hearth, cur = runtime.services, runtime.hearth, runtime.settings
    runs = svc.runs.recent(40)
    cost_today = 0.0
    blocked = egress = hidden = 0
    savings = 0.0
    chains_ok = 0
    steps_total = human_total = 0
    today = utcnow().date().isoformat()
    for r in runs:
        path = settings.traces_dir / f"{r['id']}.jsonl"
        r["cost_usd"] = 0.0
        if not path.exists():
            continue
        chains_ok += 1 if svc.verify_trace(path).ok else 0
        r["steps"] = r["human"] = 0
        for e in read_events(path):
            t, d = e["type"], e.get("data", {})
            if t in STEP_TYPES:
                r["steps"] += 1
            if e.get("actor") == "human":
                r["human"] += 1
            if t == "run_started":
                r["doc_name"] = Path(d.get("doc_path") or "").name or None
            if t == "validation_finished":
                a = d.get("analysis") or {}
                r["doc_type"] = d.get("doc_type")
                r["action"] = a.get("action")
                if a.get("action") == "switch" and a.get("saving_per_year"):
                    r["saving"] = a["saving_per_year"]
                    if r["status"] in ("awaiting_approval", "done"):
                        savings += float(a["saving_per_year"])
            if t == "llm_call_finished":
                r["cost_usd"] = d.get("cost_total_usd", r["cost_usd"])
            elif t == "policy_decision" and not d.get("allowed"):
                blocked += 1
            elif t == "tool_call_rejected":
                blocked += 1
            elif t == "egress_blocked":
                egress += 1
            elif t == "intake_finished":
                hidden += len(d.get("hidden", []))
        steps_total += r["steps"]
        human_total += r["human"]
        if r["started_at"][:10] == today:
            cost_today += r["cost_usd"]
    counts: dict[str, int] = {}
    for r in runs:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    approvals = [a.__dict__ | {"args": a.args} for a in svc.approvals.list("pending")]
    sends = queued(svc.conn)
    for a in approvals:
        a.pop("args_json", None)
        a["sends_at"] = sends.get(a["id"])
        if a["tool"] == "outbox_send":  # the whole email, as it will be sent
            draft = hearth.ledger.get("drafts", str(a["args"].get("draft_id") or ""))
            if draft is not None:
                a["email"] = {k: draft[k] for k in ("to_addr", "subject", "body")}
    return {
        "household": hearth.household.name,
        "provider": cur.llm_provider,
        "mode": cur.llm_mode,
        "model_planner": cur.model_planner,
        "model_extractor": cur.model_extractor,
        "model_ready": model_ready,
        "model_note": model_note,
        "kill": svc.kill.info(),
        "kill_last": svc.kill.last,
        "health": health_rows,
        "control": control_view(svc, settings),
        "alerts": recent_alerts(hearth),
        "confirm_above": str(svc.limits.confirm_above),
        "autonomy": svc.autonomy.describe() if svc.autonomy else [],
        "rule_suggestions": rule_suggestions(hearth),
        "rules": [
            r.to_dict()
            | {
                "text": r.describe(
                    acct.display if (acct := hearth.household.get(r.payee)) else None
                )
            }
            for r in hearth.rules.list()
            if r.status != "revoked"
        ],
        "busy": busy_label,
        "runs": runs,
        "approvals": approvals,
        "brief": hearth.ledger.brief()[-60:],
        "totals": {
            "cost_today_usd": round(cost_today, 4),
            "runs": len(runs),
            "blocked_actions": blocked,
            "egress_blocked": egress,
            "hidden_blocks": hidden,
            "savings_per_year": round(savings, 2),
            "chains_ok": chains_ok,
            "steps": steps_total,
            "human_steps": human_total,
            "status_counts": counts,
        },
        "members": hearth.household.members,
        "questions": [
            {
                "id": q["id"],
                "run_id": q["run_id"],
                "kind": q["kind"],
                "prompt": q["prompt"],
                "options": q["options"],
                "file": Path(q["path"]).name,
                "created_at": q["created_at"],
            }
            for q in hearth.questions.pending()
        ],
        "hearth_mode": cur.hearth_mode,
        "mail": {
            "reading": cur.real and cur.mail_ready,
            "sending": hearth.mailer is not None,
            "address": cur.household_email if cur.real else None,
            "poll_minutes": cur.mail_poll_minutes,
            **mail,
        },
    }
