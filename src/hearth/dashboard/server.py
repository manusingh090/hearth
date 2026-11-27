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
import json
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from hearth.agent.actions import execute_approval
from hearth.app import Runtime, inbox_files, open_runtime, process_all, stage_demo
from hearth.audit.chain import read_events, verify_file
from hearth.clock import utcnow
from hearth.config import Settings
from hearth.llm import Provider
from hearth.policy.approvals import ApprovalError

STATIC = Path(__file__).parent / "static"


class KillIn(BaseModel):
    reason: str = "stopped from the dashboard"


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
    settings.traces_dir.mkdir(parents=True, exist_ok=True)
    settings.inbox_dir.mkdir(parents=True, exist_ok=True)

    async def handle(paths: list[Path], label: str) -> None:
        busy["label"] = label
        try:
            await process_all(rt["runtime"], paths)
        finally:
            busy["label"] = None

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

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        runtime = await open_runtime(settings, provider)
        rt["runtime"] = runtime
        watcher = asyncio.create_task(watch_inbox())
        kill_watch = asyncio.create_task(runtime.services.kill.watch())
        try:
            yield
        finally:
            watcher.cancel()
            kill_watch.cancel()
            runtime.close()

    app = FastAPI(title="Hearth dashboard", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def guard(request: Request) -> None:
        if not secrets.compare_digest(request.headers.get("x-hearth-token", ""), token):
            raise HTTPException(403, "missing or wrong dashboard token")

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        return html.replace("{{TOKEN}}", token)

    @app.get("/api/state")
    def state() -> dict[str, Any]:
        runtime = rt["runtime"]
        svc, hearth, cur = runtime.services, runtime.hearth, runtime.settings
        runs = svc.runs.recent(40)
        cost_today = 0.0
        blocked = egress = hidden = 0
        today = utcnow().date().isoformat()
        for r in runs:
            path = settings.traces_dir / f"{r['id']}.jsonl"
            r["cost_usd"] = 0.0
            if not path.exists():
                continue
            for e in read_events(path):
                t, d = e["type"], e.get("data", {})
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
            if r["started_at"][:10] == today:
                cost_today += r["cost_usd"]
        approvals = [a.__dict__ | {"args": a.args} for a in svc.approvals.list("pending")]
        for a in approvals:
            a.pop("args_json", None)
        return {
            "household": hearth.household.name,
            "provider": cur.llm_provider,
            "mode": cur.llm_mode,
            "model_planner": cur.model_planner,
            "model_extractor": cur.model_extractor,
            "model_ready": model_ready,
            "model_note": model_note,
            "kill": svc.kill.info(),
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
            yield "retry: 2000\n\n"
            beat = 0
            while not await request.is_disconnected():
                for event in tail.poll():
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                beat += 1
                if beat % 50 == 0:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(0.3)

        return StreamingResponse(
            gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
        )

    @app.post("/api/kill")
    def kill(body: KillIn, request: Request) -> dict[str, Any]:
        guard(request)
        kill = rt["runtime"].services.kill
        return {"kill": kill.engage(body.reason[:200], by="human:dashboard")}

    @app.post("/api/resume")
    def resume(request: Request) -> dict[str, Any]:
        guard(request)
        return {"cleared": rt["runtime"].services.kill.clear()}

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

    @app.post("/api/approvals/{approval_id}/deny")
    def deny(approval_id: str, request: Request) -> dict[str, Any]:
        guard(request)
        try:
            rt["runtime"].services.approvals.deny(approval_id, by="human:dashboard")
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"denied": approval_id}

    @app.post("/api/demo")
    async def demo(request: Request) -> dict[str, Any]:
        guard(request)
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
