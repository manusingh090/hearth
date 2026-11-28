"""Live monitoring dashboard: what Hearth is doing, why, and what it costs, in real time.

It reads the same hash-chained traces and database the agent writes, so it shows runs
from any process (the CLI in another terminal too) and cannot drift from the record.
The same process also runs the agent: it watches inbox/, and its kill switch cancels
in-flight work here and, through the KILL file, in every other process.

Bound to 127.0.0.1 only. Every state-changing request must carry a token that is
generated at start-up and embedded in the page, so another web page open in the
same browser cannot press the buttons (no CORS is allowed, so it cannot read it).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from datetime import date
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from hearth.agent.actions import execute_approval
from hearth.agent.autopilot import rule_suggestions
from hearth.agent.followup import pay_now_under_rule
from hearth.agent.questions import QuestionError
from hearth.agent.undo import queued, send_due
from hearth.app import (
    FOLLOW_UP_EVERY_S,
    RETRY_CHECK_EVERY_S,
    Runtime,
    check_mail,
    follow_up,
    inbox_files,
    open_runtime,
    process_all,
    refresh_mail,
    stage_demo,
)
from hearth.audit.chain import read_events, verify_file
from hearth.clock import iso, utcnow
from hearth.config import Settings
from hearth.connectors.mail import MailError
from hearth.llm import Provider
from hearth.policy.approvals import ApprovalError
from hearth.policy.rules import RuleError
from hearth.runtime.killswitch import Killed

STATIC = Path(__file__).parent / "static"


class KillIn(BaseModel):
    reason: str = "stopped from the dashboard"


class ResumeIn(BaseModel):
    reason: str = ""


class RuleIn(BaseModel):
    approval_id: str | None = None  # make a rule from a payment waiting for approval
    payee: str | None = None
    max: str | None = None
    within: int = 25
    days: int = 365
    basis: str | None = None  # the amount the household was looking at


class BatchIn(BaseModel):
    ids: list[str]


class AnswerIn(BaseModel):
    answer: str


class FollowUpIn(BaseModel):
    as_of: str | None = None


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


class UploadIn(BaseModel):
    name: str
    data_b64: str


UPLOAD_SUFFIXES = {".eml", ".html", ".htm", ".txt", ".csv", ".json", ".md", ".ics", ".pdf"}
MAX_UPLOAD = 5 * 1024 * 1024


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


def create_dashboard(
    settings: Settings, provider: Provider, model_ready: bool, model_note: str
) -> FastAPI:
    token = secrets.token_urlsafe(24)
    busy: dict[str, Any] = {"task": None, "label": None}
    rt: dict[str, Runtime] = {}
    mail: dict[str, Any] = {
        "checked_at": None,
        "saved": 0,
        "skipped": 0,
        "saved_total": 0,
        "skipped_total": 0,
        "error": None,
    }
    mail_lock = asyncio.Lock()
    settings.traces_dir.mkdir(parents=True, exist_ok=True)
    settings.inbox_dir.mkdir(parents=True, exist_ok=True)

    async def handle(paths: list[Path], label: str) -> None:
        busy["label"] = label
        try:
            await process_all(rt["runtime"], paths)
            busy["label"] = "follow-ups"
            await follow_up(rt["runtime"])  # a new bank export may settle an open bill
        finally:
            busy["label"] = None

    async def follow_up_loop() -> None:
        """Every 5 minutes: retry documents the model could not handle earlier.
        Every hour: chase, reconcile and flag what is due. Nobody needs to watch."""
        await asyncio.sleep(5)
        last_follow_up = 0.0
        loop = asyncio.get_running_loop()
        while True:
            runtime = rt["runtime"]
            if not busy["label"] and not runtime.services.kill.engaged():
                busy["label"] = "follow-ups"
                try:
                    if loop.time() - last_follow_up >= FOLLOW_UP_EVERY_S:
                        await follow_up(runtime)
                        last_follow_up = loop.time()
                    else:
                        await send_due(runtime.hearth)
                        await runtime.hearth.retry_paused()
                except Killed:
                    pass  # the kill switch stopped them; nothing runs until resume
                except Exception as exc:  # never let the loop die; the run trace has details
                    print(f"follow-ups failed: {exc}")
                finally:
                    busy["label"] = None
            await asyncio.sleep(RETRY_CHECK_EVERY_S)

    async def watch_inbox() -> None:
        claimed: set[str] = set()
        while True:
            await asyncio.sleep(1.0)
            svc = rt["runtime"].services
            if not model_ready or svc.kill.engaged() or busy["label"]:
                continue
            handled = {row[0] for row in svc.conn.execute("SELECT path FROM documents")}
            fresh = [
                p
                for p in inbox_files(settings.inbox_dir)
                if p.as_posix() not in handled and p.as_posix() not in claimed
            ]
            if fresh:
                claimed.update(p.as_posix() for p in fresh)
                await handle(fresh, f"{len(fresh)} new document(s) in inbox")

    async def read_mail() -> dict[str, Any]:
        """Real mode: read new mail (read-only); the inbox watcher handles what is saved."""
        async with mail_lock:
            try:
                report = await check_mail(rt["runtime"])
                mail.update(
                    checked_at=iso(utcnow()),
                    saved=len(report.saved),
                    skipped=report.skipped,
                    saved_total=mail["saved_total"] + len(report.saved),
                    skipped_total=mail["skipped_total"] + report.skipped,
                    error=None,
                )
            except Killed:
                mail.update(checked_at=iso(utcnow()), error="kill switch engaged")
            except (MailError, OSError, Exception) as exc:  # network, login, server
                mail.update(checked_at=iso(utcnow()), error=f"{type(exc).__name__}: {exc}"[:200])
            return dict(mail)

    async def poll_mail() -> None:
        """Check the mailbox on a timer. Until the mailbox is set up, look in .env every
        30 s, so pasting an app password there is enough: no restart needed."""
        while True:
            runtime = rt["runtime"]
            if not refresh_mail(runtime):
                await asyncio.sleep(30)
                continue
            if not runtime.services.kill.engaged():
                await read_mail()
            await asyncio.sleep(runtime.settings.mail_poll_minutes * 60)

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        runtime = await open_runtime(settings, provider)
        rt["runtime"] = runtime
        tasks = [
            asyncio.create_task(watch_inbox()),
            asyncio.create_task(runtime.services.kill.watch_forever()),
            asyncio.create_task(follow_up_loop()),
        ]
        if settings.real:
            tasks.append(asyncio.create_task(poll_mail()))
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            runtime.close()

    app = FastAPI(title="Hearth dashboard", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def guard(request: Request) -> None:
        if not secrets.compare_digest(request.headers.get("x-hearth-token", ""), token):
            raise HTTPException(403, "missing or wrong dashboard token")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        version = hashlib.sha1(
            (STATIC / "style.css").read_bytes() + (STATIC / "app.js").read_bytes()
        ).hexdigest()[:10]
        for asset in ("/static/style.css", "/static/app.js"):
            html = html.replace(f'"{asset}"', f'"{asset}?v={version}"')
        return html.replace("{{TOKEN}}", token)

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        runtime = rt["runtime"]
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
            chains_ok += 1 if verify_file(path).ok else 0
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
            "autonomy": svc.autonomy.describe() if svc.autonomy else [],
            "rule_suggestions": rule_suggestions(hearth),
            "rules": [
                r.to_dict()
                | {
                    "text": r.describe(
                        hearth.household.get(r.payee).display
                        if hearth.household.get(r.payee)
                        else None
                    )
                }
                for r in hearth.rules.list()
                if r.status != "revoked"
            ],
            "busy": busy["label"],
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

    @app.get("/api/runs/{run_id}")
    def run_events(run_id: str) -> dict[str, Any]:
        path = settings.traces_dir / f"{run_id}.jsonl"
        if not path.exists():
            raise HTTPException(404, "no such run")
        report = verify_file(path)
        return {
            "run": rt["runtime"].services.runs.get(run_id),
            "events": read_events(path),
            "chain": {"ok": report.ok, "events": report.events, "error": report.error},
        }

    @app.get("/api/stream")
    async def stream(request: Request) -> StreamingResponse:
        tail = Tail(settings.traces_dir)

        async def gen():  # type: ignore[no-untyped-def]
            # A 2 KB comment first: proxies and antivirus HTTPS scanners that buffer
            # responses flush once they have seen this much, so live events get through.
            yield ":" + " " * 2048 + "\n\nretry: 2000\n\n"
            beat = 0
            while not await request.is_disconnected():
                for event in tail.poll():
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                beat += 1
                if beat % 17 == 0:  # about every 5 s, so idle connections are not cut
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.3)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/kill")
    def kill(body: KillIn, request: Request) -> dict[str, Any]:
        guard(request)
        svc = rt["runtime"].services
        return {"kill": svc.stop(body.reason[:200], by="human:dashboard")}

    @app.post("/api/resume")
    def resume(body: ResumeIn, request: Request) -> dict[str, Any]:
        guard(request)
        try:
            return {"cleared": rt["runtime"].services.resume(body.reason, by="human:dashboard")}
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/approvals/{approval_id}/approve")
    async def approve(approval_id: str, request: Request) -> dict[str, Any]:
        guard(request)
        svc = rt["runtime"].services
        if svc.kill.engaged():
            raise HTTPException(409, "kill switch is engaged")
        try:
            svc.approvals.approve(approval_id, by="human:dashboard")
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        asyncio.create_task(execute_approval(rt["runtime"].hearth, approval_id))
        return {"approved": approval_id}

    @app.post("/api/approvals/batch")
    async def approve_batch(body: BatchIn, request: Request) -> dict[str, Any]:
        """Approve several at once: each is still its own single-use approval, run in turn."""
        guard(request)
        svc = rt["runtime"].services
        if svc.kill.engaged():
            raise HTTPException(409, "kill switch is engaged")
        done, failed = [], {}
        for aid in body.ids[:20]:
            try:
                svc.approvals.approve(aid, by="human:dashboard")
                done.append(aid)
            except ApprovalError as exc:
                failed[aid] = str(exc)

        async def run_all() -> None:
            for aid in done:
                if svc.kill.engaged():
                    break
                await execute_approval(rt["runtime"].hearth, aid)

        asyncio.create_task(run_all())
        return {"approved": done, "failed": failed}

    @app.post("/api/rules")
    async def make_rule(body: RuleIn, request: Request) -> dict[str, Any]:
        guard(request)
        hearth = rt["runtime"].hearth
        payee, most, basis = body.payee, body.max, body.basis
        if body.approval_id:
            try:
                a = hearth.services.approvals.get(body.approval_id)
            except ApprovalError as exc:
                raise HTTPException(404, str(exc)) from exc
            if a.tool != "bank_pay_bill":
                raise HTTPException(422, "standing rules cover bill payments only")
            payee = str(a.args.get("payee"))
            amount = Decimal(str(a.args.get("amount", "0")))
            # Room for normal ups and downs: half as much again, rounded up to 5.
            most = most or str(((amount * Decimal("1.5")) / 5).to_integral_value(ROUND_CEILING) * 5)
            basis = str(amount)  # the bill on screen when the rule was made
        if not payee or hearth.household.get(payee) is None:
            raise HTTPException(422, "pick one of the household's accounts")
        try:
            rule = hearth.rules.create(
                "bank_pay_bill",
                payee,
                Decimal(str(most or "0")),
                within_pct=body.within,
                days=body.days,
                by="human:dashboard",
                basis=Decimal(basis) if basis else None,
            )
        except (RuleError, ArithmeticError) as exc:
            raise HTTPException(422, str(exc)) from exc
        if body.approval_id and not hearth.services.kill.engaged():
            # Check the waiting bill now, through the same checks and run as a follow-up.
            asyncio.create_task(pay_now_under_rule(hearth, body.approval_id))
        return {
            "rule": rule.to_dict() | {"text": rule.describe(hearth.household.get(payee).display)},
            "checking_now": bool(body.approval_id),
        }

    @app.post("/api/rule-suggestions/{payee}/dismiss")
    def dismiss_suggestion(payee: str, request: Request) -> dict[str, Any]:
        guard(request)
        hearth = rt["runtime"].hearth
        hearth.ledger.record_follow_up(
            f"rule_suggestion_dismissed:{payee}", "rule_suggestion_dismissed", "dashboard"
        )
        return {"dismissed": payee}

    @app.post("/api/rules/{rule_id}/{verb}")
    def change_rule(rule_id: str, verb: str, request: Request) -> dict[str, Any]:
        guard(request)
        rules = rt["runtime"].hearth.rules
        if verb not in ("revoke", "enable"):
            raise HTTPException(404, "revoke or enable")
        try:
            rule = getattr(rules, verb)(rule_id, by="human:dashboard")
        except RuleError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"rule": rule.to_dict()}

    @app.post("/api/approvals/{approval_id}/deny")
    def deny(approval_id: str, request: Request) -> dict[str, Any]:
        guard(request)
        try:
            rt["runtime"].services.approvals.deny(approval_id, by="human:dashboard")
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"denied": approval_id}

    @app.post("/api/inbox")
    def upload(body: UploadIn, request: Request) -> dict[str, Any]:
        """Drop a document into inbox/; the watcher picks it up within a second."""
        guard(request)
        name = Path(body.name.replace("\\", "/")).name.strip()
        if not name or name.startswith(".") or Path(name).suffix.lower() not in UPLOAD_SUFFIXES:
            raise HTTPException(422, "Hearth reads .pdf .eml .html .txt .csv .json .md .ics files")
        try:
            raw = base64.b64decode(body.data_b64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(422, "file content was not valid base64") from exc
        if len(raw) > MAX_UPLOAD:
            raise HTTPException(413, "file is larger than 5 MB")
        dest = settings.inbox_dir / name
        n = 1
        while dest.exists():
            dest = settings.inbox_dir / f"{Path(name).stem}-{n}{Path(name).suffix}"
            n += 1
        dest.write_bytes(raw)
        return {"saved": dest.name, "model_ready": model_ready}

    @app.post("/api/questions/{question_id}/answer")
    async def answer(question_id: str, body: AnswerIn, request: Request) -> dict[str, Any]:
        """Answer a question; Hearth then finishes that document by itself."""
        guard(request)
        runtime = rt["runtime"]
        if runtime.services.kill.engaged():
            raise HTTPException(409, "kill switch is engaged")
        if busy["label"]:
            raise HTTPException(409, f"busy: {busy['label']}; try again in a moment")
        try:
            q = runtime.hearth.record_answer(question_id, body.answer, by="human:dashboard")
        except QuestionError as exc:
            raise HTTPException(409, str(exc)) from exc

        async def go() -> None:
            busy["label"] = f"finishing {Path(q['path']).name}"
            try:
                await runtime.hearth.resume(q)
            finally:
                busy["label"] = None

        busy["task"] = asyncio.create_task(go())
        return {"answered": question_id, "answer": q["answer"]}

    @app.post("/api/followups")
    async def followups(body: FollowUpIn, request: Request) -> dict[str, Any]:
        """Follow up now on what is due. as_of fast-forwards the date, sandbox only."""
        guard(request)
        if rt["runtime"].services.kill.engaged():
            raise HTTPException(409, "kill switch is engaged")
        if busy["label"]:
            raise HTTPException(409, f"busy: {busy['label']}")
        day = None
        if body.as_of:
            if settings.real:
                raise HTTPException(409, "real mode always uses the real date")
            try:
                day = date.fromisoformat(body.as_of)
            except ValueError as exc:
                raise HTTPException(422, "as_of must be YYYY-MM-DD") from exc

        async def go() -> None:
            busy["label"] = "follow-ups"
            try:
                await follow_up(rt["runtime"], day)
            finally:
                busy["label"] = None

        busy["task"] = asyncio.create_task(go())
        return {"started": True, "as_of": day.isoformat() if day else None}

    @app.post("/api/mail/check")
    async def mail_check(request: Request) -> dict[str, Any]:
        guard(request)
        if not settings.real:
            raise HTTPException(409, "the mailbox is read only in real mode; see REAL_LIFE.md")
        if not refresh_mail(rt["runtime"]):
            raise HTTPException(
                409, "the mailbox is not set up: add HEARTH_IMAP_PASSWORD to .env (REAL_LIFE.md)"
            )
        if rt["runtime"].services.kill.engaged():
            raise HTTPException(409, "kill switch is engaged")
        return await read_mail()

    @app.post("/api/demo")
    async def demo(request: Request) -> dict[str, Any]:
        guard(request)
        if settings.real:
            raise HTTPException(409, "the demo uses the fictional household: not in real mode")
        if not model_ready:
            raise HTTPException(409, model_note)
        if busy["label"]:
            raise HTTPException(409, f"busy: {busy['label']}")
        if rt["runtime"].services.kill.engaged():
            raise HTTPException(409, "kill switch is engaged")
        paths = stage_demo(settings)
        busy["task"] = asyncio.create_task(handle(paths, "demo inbox"))
        return {"started": [p.name for p in paths]}

    return app
