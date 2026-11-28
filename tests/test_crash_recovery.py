"""After a hard crash (power cut, taskkill): nothing stays "running" for ever, the run's
own trace says it was interrupted, and its document is handled again."""

import asyncio
import dataclasses
import shutil
from datetime import date, timedelta

import pytest

from hearth.app import open_runtime
from hearth.audit.chain import read_events, verify_file
from hearth.clock import iso, utcnow
from hearth.llm import ScriptedLLM
from hearth.runtime import liveness
from hearth.runtime.services import Services

from .conftest import REPO
from .fake_model import FakeModel

BILL = REPO / "fixtures" / "demo-inbox" / "02-larkfield-mobile-bill.txt"


@pytest.fixture
def cr_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings, llm_mode="live", planner_mode="batch", today=date(2026, 11, 28)
    )


def _crashed_process(settings, beat_ago_s, name="inbox/02-larkfield-mobile-bill.txt"):
    """A process that started a run and then died (its last check-in was beat_ago_s ago)."""
    dead = Services.build(settings)
    liveness.register(dead.conn, dead.process_id, "runtime")
    ctx = dead.start_run(scope=[], doc_path=name, kind="text")
    ctx.set_stage("extract")
    old = iso(utcnow() - timedelta(seconds=beat_ago_s))
    dead.conn.execute("UPDATE processes SET beat_at = ? WHERE id = ?", (old, dead.process_id))
    return ctx.run_id


def test_a_run_left_by_a_dead_process_is_closed_as_interrupted(cr_settings):
    stuck = _crashed_process(cr_settings, beat_ago_s=300)
    alive = _crashed_process(cr_settings, beat_ago_s=5, name="inbox/other.txt")

    async def go():
        rt = await open_runtime(cr_settings, provider=ScriptedLLM(FakeModel()), start_sandbox=False)
        try:
            runs = {r["id"]: r for r in rt.services.runs.recent(10)}
            return runs, rt.hearth.ledger.brief()
        finally:
            rt.close()

    runs, brief = asyncio.run(go())
    assert runs[stuck]["status"] == "failed"
    assert runs[stuck]["reason"] == liveness.INTERRUPTED
    assert runs[alive]["status"] == "running", "its owner checked in 5 s ago: alive"
    trace = cr_settings.traces_dir / f"{stuck}.jsonl"
    assert [e["type"] for e in read_events(trace)][-2:] == ["run_interrupted", "run_finished"]
    assert verify_file(trace).ok
    assert any(b["title"] == "Interrupted: 02-larkfield-mobile-bill.txt" for b in brief)


def test_an_interrupted_document_is_handled_again(cr_settings):
    _crashed_process(cr_settings, beat_ago_s=300)

    async def go():
        rt = await open_runtime(cr_settings, provider=ScriptedLLM(FakeModel()), start_sandbox=False)
        try:
            return await rt.hearth.process(BILL)
        finally:
            rt.close()

    r = asyncio.run(go())
    assert r.status == "awaiting_approval", "not skipped as already handled"


def test_a_kill_does_not_list_a_dead_process_run_as_in_progress(cr_settings):
    stuck = _crashed_process(cr_settings, beat_ago_s=300)
    svc = Services.build(cr_settings)
    svc.stop("checking", by="human:test")
    record = svc.control.records()[-1]["data"]
    assert stuck not in record["runs_in_progress"]


def test_a_cleanly_closed_process_is_not_mistaken_for_a_live_one(cr_settings):
    async def go():
        rt = await open_runtime(cr_settings, provider=ScriptedLLM(FakeModel()), start_sandbox=False)
        pid = rt.services.process_id
        rt.close()
        return pid

    pid = asyncio.run(go())
    conn = Services.build(cr_settings).conn
    assert conn.execute("SELECT stopped_at FROM processes WHERE id = ?", (pid,)).fetchone()[0]
