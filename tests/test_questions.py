"""Ask, then carry on: an unclear document gets one question, and the answer finishes it."""

import asyncio
import copy
import dataclasses
import shutil
import socket
from datetime import date

import pytest

from hearth.agent.questions import QuestionError
from hearth.app import open_runtime
from hearth.audit.chain import read_events
from hearth.llm import ScriptedLLM

from .conftest import REPO
from .fake_model import EXTRACTIONS, FakeModel

KESTREL = EXTRACTIONS["01-kestrel-broadband-renewal.eml"]


def _variant(**renewal):
    ext = copy.deepcopy(KESTREL)
    ext["renewal"].update(renewal)
    return ext


UNCLEAR = _variant(
    current_plan_name=None,
    plans=[
        {"name": "Fibre 150 Flex", "monthly_price": 39.0, "speed_mbps": 150, "contract_months": 0},
        {
            "name": "Fibre 150 Loyalty 12",
            "monthly_price": 31.0,
            "speed_mbps": 150,
            "contract_months": 12,
        },
        {
            "name": "Fibre 70 Saver 12",
            "monthly_price": 26.0,
            "speed_mbps": 70,
            "contract_months": 12,
        },
    ],
)
NEW_REF = _variant(account_reference="KB-999999")


class CountingModel(FakeModel):
    def __init__(self, extractions):
        super().__init__(extractions)
        self.purposes: list[str] = []

    def __call__(self, purpose, req, index):
        self.purposes.append(purpose)
        return super().__call__(purpose, req, index)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def q_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings,
        llm_mode="live",
        planner_mode="batch",
        today=date(2026, 11, 28),
        sandbox_port=_free_port(),
    )


def _doc(tmp_path, name):
    path = tmp_path / name
    path.write_text(f"Kestrel Broadband renewal options ({name}).", encoding="utf-8")
    return path


def _go(settings, model, job):
    async def main():
        rt = await open_runtime(settings, provider=ScriptedLLM(model))
        try:
            return await job(rt)
        finally:
            rt.close()

    return asyncio.run(main())


def test_an_unclear_current_plan_is_asked_then_the_switch_finishes_by_itself(q_settings, tmp_path):
    doc = _doc(tmp_path, "kestrel-unclear.txt")
    model = CountingModel({**EXTRACTIONS, doc.name: UNCLEAR})

    async def job(rt):
        first = await rt.hearth.process(doc)
        asked = rt.hearth.questions.pending()
        known = rt.services.conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        calls_before = list(model.purposes)
        with pytest.raises(QuestionError, match="answer with one of"):
            rt.hearth.record_answer(asked[0]["id"], "Fibre 900", by="test")
        done = await rt.hearth.answer(asked[0]["id"], "fibre 150 flex", by="human:test")
        with pytest.raises(QuestionError, match="not waiting"):
            rt.hearth.record_answer(asked[0]["id"], "Fibre 150 Flex", by="test")
        pending = rt.services.approvals.list("pending")
        return first, asked, known, calls_before, done, pending

    first, asked, known, calls_before, done, pending = _go(q_settings, model, job)
    assert first.status == "awaiting_answer", first.reason
    assert [q["kind"] for q in asked] == ["which_current_plan"]
    assert asked[0]["options"] == ["Fibre 150 Flex", "Fibre 150 Loyalty 12", "Fibre 70 Saver 12"]
    assert known == 0, "an unanswered document is not marked as handled"
    assert not any(p.startswith("plan") for p in calls_before), "asked before any planning"
    extractions = [p for p in model.purposes if p.startswith("extract")]
    assert len(extractions) == 1, "the document is not read by the model a second time"
    assert done.status == "awaiting_approval", done.reason
    assert [a.tool for a in pending] == ["portal_confirm_switch"]
    assert "Fibre 150 Flex to Fibre 150 Loyalty 12" in pending[0].display
    events = read_events(q_settings.traces_dir / f"{done.run_id}.jsonl")
    resumed = [e for e in events if e["type"] == "resumed_with_answer"]
    assert (
        resumed
        and resumed[0]["actor"] == "human"
        and resumed[0]["data"]["answer"] == "Fibre 150 Flex"
    )


def test_a_new_account_reference_is_confirmed_once_and_remembered(q_settings, tmp_path):
    first_doc, second_doc = (
        _doc(tmp_path, "kestrel-newref.txt"),
        _doc(tmp_path, "kestrel-newref-2.txt"),
    )
    model = FakeModel({**EXTRACTIONS, first_doc.name: NEW_REF, second_doc.name: NEW_REF})

    async def job(rt):
        first = await rt.hearth.process(first_doc)
        q = rt.hearth.questions.pending()[0]
        done = await rt.hearth.answer(q["id"], "Yes", by="test")
        later = await rt.hearth.process(second_doc)
        return first, q, done, later, rt.hearth.questions.pending()

    first, q, done, later, still = _go(q_settings, model, job)
    assert first.status == "awaiting_answer"
    assert q["kind"] == "confirm_account" and q["options"] == ["Yes", "No"]
    assert "KB-999999" in q["prompt"] and "KB-300417" in q["prompt"]
    assert done.status == "awaiting_approval", done.reason
    assert later.status == "awaiting_approval", "the answer is remembered for that reference"
    assert still == []


def test_no_means_filed_now_and_next_time(q_settings, tmp_path):
    first_doc, second_doc = (
        _doc(tmp_path, "kestrel-newref.txt"),
        _doc(tmp_path, "kestrel-newref-2.txt"),
    )
    model = FakeModel({**EXTRACTIONS, first_doc.name: NEW_REF, second_doc.name: NEW_REF})

    async def job(rt):
        await rt.hearth.process(first_doc)
        q = rt.hearth.questions.pending()[0]
        done = await rt.hearth.answer(q["id"], "no", by="test")
        later = await rt.hearth.process(second_doc)
        return done, later, rt.services.approvals.list("pending"), rt.hearth.ledger.brief()

    done, later, pending, brief = _go(q_settings, model, job)
    assert done.status == "done" and later.status == "done"
    assert pending == [], "nothing is prepared for an account that is not ours"
    assert sum(b["title"].startswith("Filed kestrel-newref") for b in brief) == 2


def test_the_dashboard_lists_questions_and_needs_the_token_to_answer(q_settings, home, tmp_path):
    import re
    import time

    from fastapi.testclient import TestClient

    from hearth.dashboard.server import create_dashboard

    doc = _doc(tmp_path, "kestrel-unclear.txt")
    q_settings.inbox_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(doc, q_settings.inbox_dir / doc.name)
    model = FakeModel({**EXTRACTIONS, doc.name: UNCLEAR})
    client = TestClient(
        create_dashboard(q_settings, ScriptedLLM(model), True, "", allowed_hosts=["testserver"])
    )
    with client:
        token = {
            "X-Hearth-Token": re.search(
                r'name="hearth-token" content="([^"]+)"', client.get("/").text
            ).group(1)
        }
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            questions = client.get("/api/state").json()["questions"]
            if questions:
                break
            time.sleep(0.3)
        assert questions and questions[0]["file"] == doc.name
        url = f"/api/questions/{questions[0]['id']}/answer"
        assert client.post(url, json={"answer": "Fibre 150 Flex"}).status_code == 403
        assert client.post(url, json={"answer": "nonsense"}, headers=token).status_code == 409
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            res = client.post(url, json={"answer": "Fibre 150 Flex"}, headers=token)
            if res.status_code == 200:
                break
            time.sleep(0.3)
        assert res.json() == {"answered": questions[0]["id"], "answer": "Fibre 150 Flex"}
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = client.get("/api/state").json()
            if any(r["status"] == "awaiting_approval" for r in state["runs"]) and not state["busy"]:
                break
            time.sleep(0.3)
        assert state["questions"] == []
        assert any(r["status"] == "awaiting_approval" for r in state["runs"])


def test_an_answered_question_leaves_needs_you(q_settings, tmp_path):
    doc = _doc(tmp_path, "kestrel-unclear.txt")
    model = FakeModel({**EXTRACTIONS, doc.name: UNCLEAR})

    async def job(rt):
        first = await rt.hearth.process(doc)
        q = rt.hearth.questions.pending()[0]
        await rt.hearth.answer(q["id"], "Fibre 150 Flex", by="test")
        return [b for b in rt.hearth.ledger.brief() if b["run_id"] == first.run_id]

    items = _go(q_settings, model, job)
    assert items and all(b["section"] == "done" for b in items)
    assert "You answered: Fibre 150 Flex." in items[0]["body"]


def test_a_bill_number_is_never_taken_for_an_account_number():
    from hearth.extract.schemas import BillFacts
    from hearth.household import Household
    from hearth.validate.bill import analyse_bill

    hh = Household.load(REPO / "fixtures" / "household")

    class NoLedger:
        def find_payment(self, *a, **k):
            return []

        def rows(self, *a, **k):
            return []

    facts = BillFacts(
        supplier_name="Ashcombe Water",
        account_reference="AGW-1234",
        bill_reference="AGW-1234",
        total_due=10.0,
    )
    a = analyse_bill(facts, hh, NoLedger(), date(2026, 11, 28))
    codes = {f.code for f in a.findings}
    assert a.account is not None and a.account.key == "ashcombe-water"
    assert "reference_is_bill_number" in codes and "account_match_uncertain" not in codes
