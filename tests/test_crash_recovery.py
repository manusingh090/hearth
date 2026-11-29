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


# --- a payment cut off mid-call ------------------------------------------------------------


def _port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def _cut_off_payment(rt, bank_took_it: bool):
    """Approve the bill's payment, then 'crash' after the approval was used: the bank may or
    may not have taken it; Hearth recorded nothing."""
    import httpx

    await rt.hearth.process(BILL)
    [a] = rt.services.approvals.list("pending")
    rt.services.approvals.approve(a.id, by="human:test")
    assert rt.services.approvals.consume(a.tool, a.args) is not None
    if bank_took_it:
        async with httpx.AsyncClient(trust_env=False) as client:
            body = {**a.args, "key": a.id}
            await client.post(f"{rt.hearth.endpoints.bank}/payments", json=body)
    old = iso(utcnow() - timedelta(minutes=10))
    rt.services.conn.execute("UPDATE approvals SET used_at = ? WHERE id = ?", (old, a.id))
    return a


def _sandbox_settings(cr_settings):
    return dataclasses.replace(cr_settings, sandbox_port=_port())


def test_a_cut_off_payment_the_bank_took_is_recorded_not_paid_again(cr_settings):
    from hearth.app import follow_up

    settings = _sandbox_settings(cr_settings)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            a = await _cut_off_payment(rt, bank_took_it=True)
            runs = await follow_up(rt)
            return a, runs, rt.hearth.ledger.rows("bills"), rt.services.approvals.list("pending")
        finally:
            rt.close()

    a, runs, bills, pending = asyncio.run(go())
    checked = [r for r in runs if "with the bank" in r.file]
    assert [r.status for r in checked] == ["done"], [(r.file, r.reason) for r in runs]
    assert [b["status"] for b in bills] == ["paid"]
    assert pending == [], "nothing asks to pay it again"


def test_a_cut_off_payment_the_bank_never_took_is_asked_for_again_once(cr_settings):
    from hearth.app import follow_up

    settings = _sandbox_settings(cr_settings)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            a = await _cut_off_payment(rt, bank_took_it=False)
            first = await follow_up(rt)
            second = await follow_up(rt)
            return a, first, second, rt.services.approvals.list("pending")
        finally:
            rt.close()

    a, first, second, pending = asyncio.run(go())
    assert [r.status for r in first if "with the bank" in r.file] == ["awaiting_approval"]
    assert not [r for r in second if "with the bank" in r.file], "checked once"
    assert len(pending) == 1 and pending[0].args == a.args and pending[0].id != a.id
    assert "bank confirms it was not made" in pending[0].why


def test_the_bank_never_pays_the_same_key_twice(cr_settings):
    import httpx

    settings = _sandbox_settings(cr_settings)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            body = {"payee": "larkfield-mobile", "amount": "21.60", "reference": "R", "key": "k1"}
            async with httpx.AsyncClient(trust_env=False) as client:
                one = (await client.post(f"{rt.hearth.endpoints.bank}/payments", json=body)).json()
                two = (await client.post(f"{rt.hearth.endpoints.bank}/payments", json=body)).json()
            return one, two
        finally:
            rt.close()

    one, two = asyncio.run(go())
    assert one["payment_id"] == two["payment_id"] and two.get("repeat") is True


def test_when_the_bank_cannot_be_reached_the_check_is_tried_again_later(cr_settings):
    from hearth.app import follow_up

    settings = _sandbox_settings(cr_settings)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            a = await _cut_off_payment(rt, bank_took_it=False)
            rt.sandbox.stop()
            runs = await follow_up(rt)
            return a, runs, rt.hearth.ledger.follow_up_keys()
        finally:
            rt.close()

    a, runs, keys = asyncio.run(go())
    assert [r.status for r in runs if "with the bank" in r.file] == ["needs_human"]
    assert f"payment_check:{a.id}" not in keys, "asked again at the next follow-up"


# --- a payment whose reply is lost: never paid twice, the bill always settled ---------------


def _bank_payments(settings):
    import json

    path = settings.out_dir / "sandbox" / "state.json"
    return json.loads(path.read_text(encoding="utf-8"))["payments"] if path.exists() else []


def _lossy_bank(monkeypatch, reaches_bank: bool):
    """The bank call fails after (or before) the bank has taken the payment."""
    from hearth.tools import portal
    from hearth.tools.base import ToolError
    from hearth.tools.handlers import bank

    real = portal.call_json

    async def lossy(client, method, url, **kw):
        if url.endswith("/payments") and method == "POST":
            if reaches_bank:
                await real(client, method, url, **kw)
            raise ToolError("timed out waiting for the bank")
        return await real(client, method, url, **kw)

    monkeypatch.setattr(bank, "call_json", lossy)
    return lambda: monkeypatch.setattr(bank, "call_json", real)


async def _approve_and_pay(rt, approval_id):
    from hearth.agent.actions import execute_approval

    rt.services.approvals.approve(approval_id, by="human:test")
    return await execute_approval(rt.hearth, approval_id)


def _paid_pence(rt):
    return [r[0] for r in rt.services.conn.execute("SELECT amount_pence FROM payments")]


def test_a_payment_whose_reply_was_lost_is_confirmed_with_the_bank_not_retried(
    cr_settings, monkeypatch
):
    settings = _sandbox_settings(cr_settings)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            await rt.hearth.process(BILL)
            [a] = rt.services.approvals.list("pending")
            _lossy_bank(monkeypatch, reaches_bank=True)
            result = await _approve_and_pay(rt, a.id)
            return (
                result,
                rt.services.approvals.list("pending"),
                rt.hearth.ledger.rows("bills"),
                _paid_pence(rt),
            )
        finally:
            rt.close()

    result, pending, bills, capped = asyncio.run(go())
    assert result["ok"], result
    assert pending == [], "no retry is offered for a payment the bank took"
    assert [b["status"] for b in bills] == ["paid"]
    assert [p["amount"] for p in _bank_payments(settings)] == [21.6]
    assert capped == [2160], "counted against the caps although the call never returned"


def test_a_retry_carries_the_first_key_so_the_bank_never_pays_twice(cr_settings, monkeypatch):
    """The judge's case: the first attempt reached the bank, Hearth could not check, and a
    person approved the retry. One payment, and the bill is settled."""
    from hearth.agent import actions

    settings = _sandbox_settings(cr_settings)

    async def cannot_ask(hearth, ctx, key):
        return None  # the bank lookup is down too

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            await rt.hearth.process(BILL)
            [first] = rt.services.approvals.list("pending")
            restore = _lossy_bank(monkeypatch, reaches_bank=True)
            monkeypatch.setattr(actions, "bank_has", cannot_ask)
            failed = await _approve_and_pay(rt, first.id)
            [retry] = rt.services.approvals.list("pending")
            restore()
            done = await _approve_and_pay(rt, retry.id)
            return failed, retry, done, rt.hearth.ledger.rows("bills"), _paid_pence(rt)
        finally:
            rt.close()

    failed, retry, done, bills, capped = asyncio.run(go())
    assert not failed["ok"] and "same payment key" in retry.why
    assert done["ok"]
    payments = _bank_payments(settings)
    assert len(payments) == 1, "the retry reached the bank with the first key: no second payment"
    assert [b["status"] for b in bills] == ["paid"], "found by payee and amount, not by run"
    assert capped == [2160]


def test_a_retry_after_a_payment_that_never_reached_the_bank_pays_once(cr_settings, monkeypatch):
    settings = _sandbox_settings(cr_settings)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            await rt.hearth.process(BILL)
            [first] = rt.services.approvals.list("pending")
            restore = _lossy_bank(monkeypatch, reaches_bank=False)
            await _approve_and_pay(rt, first.id)
            [retry] = rt.services.approvals.list("pending")
            restore()
            done = await _approve_and_pay(rt, retry.id)
            return retry, done, rt.hearth.ledger.rows("bills")
        finally:
            rt.close()

    retry, done, bills = asyncio.run(go())
    assert "confirms the first attempt was not paid" in retry.why
    assert done["ok"] and [b["status"] for b in bills] == ["paid"]
    assert len(_bank_payments(settings)) == 1
