"""When the model is down: switch to the backup model, or pause and try again later."""

import asyncio
import dataclasses
import shutil
from datetime import date, timedelta

import pytest

from hearth.app import open_runtime
from hearth.audit.chain import read_events
from hearth.clock import utcnow
from hearth.config import fallback_models
from hearth.llm import LLMError, LLMUnavailable, ScriptedLLM

from .conftest import REPO
from .fake_model import FakeModel

BILL = REPO / "fixtures" / "demo-inbox" / "02-larkfield-mobile-bill.txt"


class FlakyModel(FakeModel):
    """FakeModel behind an outage: `down` says which models are down right now."""

    def __init__(self, down=None, error=LLMUnavailable):
        super().__init__()
        self.down = down if down is not None else set()
        self.error = error
        self.models_used: list[str] = []

    def __call__(self, purpose, req, index):
        if "*" in self.down or req.model in self.down:
            raise self.error(f"{req.model}: gave up after 4 attempts (HTTP 429)")
        self.models_used.append(req.model)
        return super().__call__(purpose, req, index)


@pytest.fixture
def out_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings, llm_mode="live", planner_mode="batch", today=date(2026, 11, 28)
    )


def _go(settings, model, job):
    async def main():
        rt = await open_runtime(settings, provider=ScriptedLLM(model), start_sandbox=False)
        try:
            return await job(rt)
        finally:
            rt.close()

    return asyncio.run(main())


def _types(settings, run_id):
    return [e for e in read_events(settings.traces_dir / f"{run_id}.jsonl")]


def test_the_backup_model_takes_over_when_the_planner_model_is_down(out_settings):
    model = FlakyModel(down={out_settings.model_planner})

    async def job(rt):
        return await rt.hearth.process(BILL)

    r = _go(out_settings, model, job)
    assert r.status == "awaiting_approval", r.reason
    events = _types(out_settings, r.run_id)
    switched = [e["data"] for e in events if e["type"] == "llm_fallback"]
    assert switched and switched[0]["fallback"] == out_settings.model_extractor
    assert out_settings.model_planner not in model.models_used


def test_a_document_paused_by_an_outage_finishes_by_itself_later(out_settings):
    model = FlakyModel(down={"*"})

    async def job(rt):
        first = await rt.hearth.process(BILL)
        conn = rt.services.conn
        paused = conn.execute("SELECT status, attempts, next_at FROM paused").fetchone()
        known = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        too_soon = await rt.hearth.retry_paused()
        model.down = set()  # the model is back
        later = await rt.hearth.retry_paused(utcnow() + timedelta(minutes=6))
        after = conn.execute("SELECT status FROM paused").fetchone()[0]
        brief = rt.hearth.ledger.brief()
        return first, tuple(paused), known, too_soon, later, after, brief

    first, paused, known, too_soon, later, after, brief = _go(out_settings, model, job)
    assert first.status == "needs_human" and "model unavailable" in first.reason
    assert paused[:2] == ("waiting", 1) and known == 0, "not marked as handled"
    assert too_soon == [], "retries wait their turn"
    assert [r.status for r in later] == ["awaiting_approval"]
    assert after == "done"
    stale = [b for b in brief if b["run_id"] == first.run_id]
    assert stale and all(b["section"] == "done" for b in stale)
    assert stale[0]["title"].startswith("Sorted: Could not finish")
    retry_events = [e["type"] for e in _types(out_settings, later[0].run_id)]
    assert "retrying_paused_document" in retry_events


def test_hearth_stops_retrying_after_the_last_attempt(out_settings):
    model = FlakyModel(down={"*"})

    async def job(rt):
        await rt.hearth.process(BILL)
        when = utcnow()
        for hours in (1, 2, 3, 8, 20):
            await rt.hearth.retry_paused(when + timedelta(hours=hours))
        row = rt.services.conn.execute("SELECT status, attempts FROM paused").fetchone()
        last = rt.hearth.ledger.brief()[-1]
        return tuple(row), last

    row, last = _go(out_settings, model, job)
    assert row == ("gave_up", 5)
    assert "tried several times" in last["body"]


def test_other_model_errors_are_not_retried_by_themselves_but_a_redrop_runs_again(
    out_settings,
):
    model = FlakyModel(down={"*"}, error=LLMError)

    async def job(rt):
        r = await rt.hearth.process(BILL)
        conn = rt.services.conn
        counts = (
            conn.execute("SELECT COUNT(*) FROM paused").fetchone()[0],
            conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0],
        )
        model.down = set()  # fixed
        again = await rt.hearth.process(BILL)
        return r, counts, again

    r, (paused, known), again = _go(out_settings, model, job)
    assert r.status == "needs_human" and paused == 0
    assert known == 0, "not finished, so not counted as handled"
    assert again.status == "awaiting_approval", "dropping it again does the job"


class KilledDuringOutage(FlakyModel):
    """The model fails, and the household pulls the kill switch at that moment."""

    kill = None

    def __call__(self, purpose, req, index):
        if self.kill is not None and req.model in self.down:
            self.kill.engage("pulled while the model was down")
        return super().__call__(purpose, req, index)


def test_a_kill_during_an_outage_stops_the_switch_to_the_backup_model(out_settings):
    model = KilledDuringOutage(down={out_settings.model_extractor})

    async def job(rt):
        model.kill = rt.services.kill
        return await rt.hearth.process(BILL)

    r = _go(out_settings, model, job)
    assert r.status == "killed", r.reason
    types = [e["type"] for e in _types(out_settings, r.run_id)]
    assert "llm_fallback" not in types, "no backup model after a kill"
    assert model.models_used == [], "no model call at all after the kill"
    assert "run_killed" in types


def test_backup_model_choice(settings):
    s = dataclasses.replace(settings, model_planner="big", model_extractor="small")
    assert fallback_models(s, "big") == ["small"]
    assert fallback_models(s, "small") == ["big"]
    s = dataclasses.replace(s, model_fallback="other")
    assert fallback_models(s, "big") == ["other", "small"]
    same = dataclasses.replace(settings, model_planner="one", model_extractor="one")
    assert fallback_models(same, "one") == []


def test_an_outage_raises_one_alert(out_settings):
    from hearth.agent.alerts import recent

    model = FlakyModel(down={"*"})

    async def job(rt):
        await rt.hearth.process(BILL)
        await rt.hearth.process(
            REPO / "fixtures" / "demo-inbox" / "01-kestrel-broadband-renewal.eml"
        )
        return recent(rt.hearth)

    alerts = _go(out_settings, model, job)
    assert [a["subject"] for a in alerts] == ["Hearth could not reach its model"]
    assert alerts[0]["status"] == "on dashboard", "the sandbox has no mailbox: it stays here"


def test_a_document_counted_as_handled_after_a_crash_is_run_again(out_settings):
    """Documents an older Hearth recorded as handled although their run failed."""

    async def job(rt):
        conn = rt.services.conn
        ctx = rt.services.start_run(scope=[], doc_path="inbox/x", kind="text")
        ctx.finish("failed", "internal error: KeyError: 'x'")
        import hashlib

        sha = hashlib.sha256(BILL.read_bytes()).hexdigest()
        conn.execute(
            "INSERT INTO documents (sha256, path, first_run_id, seen_at) VALUES (?, ?, ?, ?)",
            (sha, BILL.as_posix(), ctx.run_id, "2026-11-28T00:00:00Z"),
        )
        retried = await rt.hearth.process(BILL)
        duplicate = await rt.hearth.process(BILL)
        return retried, duplicate

    retried, duplicate = _go(out_settings, FlakyModel(), job)
    assert retried.status == "awaiting_approval", retried.reason
    assert duplicate.status == "done"
    assert "(waiting for approval" in duplicate.reason, "says what really happened"


def test_a_model_reply_that_was_not_valid_json_is_sampled_again(tmp_path, monkeypatch):
    """Groq answers 400 json_validate_failed when the model's sampled output isn't valid
    JSON: asking again usually works, so it is retried like a 429. Any other 400 is not."""
    import httpx

    from hearth.llm import LLMError, OpenAICompatLLM

    async def no_wait(_s):
        return None

    monkeypatch.setattr("hearth.llm.asyncio.sleep", no_wait)
    bad = {"error": {"message": "Failed to generate JSON. Please adjust your prompt.",
                     "code": "json_validate_failed"}}  # fmt: skip
    replies = [httpx.Response(400, json=bad), httpx.Response(200, json={"ok": True})]

    def handler(request):
        return replies.pop(0)

    llm = OpenAICompatLLM("groq", "https://api.example.test/v1", "key", tmp_path)
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    assert asyncio.run(llm.post_chat({})) == {"ok": True}

    other = [httpx.Response(400, json={"error": {"message": "model does not support tools"}})]
    llm._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: other.pop(0)))
    with pytest.raises(LLMError, match="400"):
        asyncio.run(llm.post_chat({}))
