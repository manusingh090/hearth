"""Follow-ups: Hearth keeps going after the first document, with nobody watching."""

import asyncio
import dataclasses
import shutil
from datetime import date, timedelta

import pytest

from hearth.app import follow_up, open_runtime
from hearth.audit.chain import read_events, verify_file
from hearth.clock import iso, utcnow
from hearth.disclosure import SUPPLIER_DISCLOSURE
from hearth.llm import ScriptedLLM

from .conftest import REPO
from .fake_model import FakeModel

DEMO = REPO / "fixtures" / "demo-inbox"


@pytest.fixture
def fu_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings, llm_mode="live", planner_mode="batch", today=date(2026, 12, 5)
    )


def _go(settings, job):
    async def main():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()), start_sandbox=False)
        try:
            return await job(rt)
        finally:
            rt.close()

    return asyncio.run(main())


def _open_bill(rt, **over):
    fields = dict(
        account_key="larkfield-mobile",
        supplier="Larkfield Mobile",
        bill_reference="LM-2611-0447",
        period_start="2026-11-01",
        period_end="2026-11-30",
        printed_total_pence=2160,
        computed_total_pence=2160,
        due_date="2026-12-12",
        status="due",
        note="",
    )
    fields.update(over)
    return rt.hearth.ledger.record_bill("run_seed", "sha_seed", **fields)


def test_a_bank_export_settles_an_open_bill_and_withdraws_its_payment_approval(
    fu_settings, tmp_path
):
    csv = tmp_path / "bank-december.csv"
    csv.write_text(
        "txn_id,date,description,amount_gbp,category\n"
        "D-1,2026-12-01,LARKFIELD MOBILE DD,-21.60,bills\n"
        "D-2,2026-12-02,Groceries,-40.00,food\n",
        encoding="utf-8",
    )

    async def job(rt):
        bill = await rt.hearth.process(DEMO / "02-larkfield-mobile-bill.txt")
        waiting = rt.services.approvals.list("pending")
        bank = await rt.hearth.process(csv)
        runs = await follow_up(rt)
        again = await follow_up(rt)
        row = rt.hearth.ledger.rows("bills")[0]
        return bill, waiting, bank, runs, again, row, rt.services.approvals.get(waiting[0].id)

    bill, waiting, bank, runs, again, row, approval = _go(fu_settings, job)
    assert bill.status == "awaiting_approval" and [a.tool for a in waiting] == ["bank_pay_bill"]
    assert bank.status == "done", bank.reason
    assert [(r.file, r.status) for r in runs] == [("Larkfield Mobile bill paid", "done")]
    assert row["status"] == "paid" and "2026-12-01" in row["note"]
    assert approval.status == "denied", "a bill paid in the bank can never be paid again"
    assert again == [], "nothing is done twice"
    trace = fu_settings.traces_dir / f"{runs[0].run_id}.jsonl"
    assert verify_file(trace).ok
    types = [e["type"] for e in read_events(trace)]
    assert "follow_up_started" in types and "verify_finished" in types
    assert not any(e["actor"] == "human" for e in read_events(trace))


def test_a_bill_is_flagged_when_due_soon_and_escalated_when_overdue(fu_settings):
    async def job(rt):
        _open_bill(rt)
        early = await follow_up(rt, date(2026, 12, 5))
        soon = await follow_up(rt, date(2026, 12, 10))
        late = await follow_up(rt, date(2026, 12, 13))
        brief = rt.hearth.ledger.brief()
        return early, soon, late, brief

    early, soon, late, brief = _go(fu_settings, job)
    assert early == []
    assert [r.status for r in soon] == ["done"]
    assert [r.status for r in late] == ["needs_human"]
    titles = [b["title"] for b in brief if b["section"] == "action_needed"]
    assert "Larkfield Mobile bill due in 2 day(s)" in titles
    assert "Larkfield Mobile bill is overdue" in titles


def test_a_silent_insurer_is_chased_twice_then_handed_to_a_person(fu_settings):
    async def job(rt):
        led = rt.hearth.ledger
        claim = led.record_claim(
            "run_seed",
            "sha_seed",
            account_key="brightwell-home-cover",
            organisation="Brightwell Home Cover",
            reference="BHC77124",
            subject="kitchen leak",
            amount_pence=21000,
            status="pending",
            follow_up_date="2026-12-03",
            note="",
        )
        first = await follow_up(rt, date(2026, 12, 4))
        same_day = await follow_up(rt, date(2026, 12, 4))
        after_first = led.get("claims", claim)["follow_up_date"]
        second = await follow_up(rt, date(2026, 12, 11))
        third = await follow_up(rt, date(2026, 12, 18))
        drafts = led.rows("drafts")
        pending = rt.services.approvals.list("pending")
        return first, same_day, after_first, second, third, drafts, pending

    first, same_day, after_first, second, third, drafts, pending = _go(fu_settings, job)
    assert [r.status for r in first] == ["awaiting_approval"]
    assert same_day == []
    assert after_first == "2026-12-11", "next check five working days later"
    assert [r.status for r in second] == ["awaiting_approval"]
    assert [r.status for r in third] == ["needs_human"], "after two chases, a person calls"
    assert len(drafts) == 2 and {d["to_addr"] for d in drafts} == {
        "claims@brightwell-home-cover.test"
    }
    body = drafts[0]["body"]
    assert "£210.00" in body and "I am Hearth, an AI agent" in body
    assert SUPPLIER_DISCLOSURE in body, "it says an AI agent wrote it"
    assert "kitchen leak" not in body, "nothing copied from the document"
    assert "my claim" not in body, "never written as if a person sent it"
    assert [a.tool for a in pending] == ["outbox_send", "outbox_send"], "sending needs you"


def test_an_unconfirmed_switch_is_flagged_a_week_before_renewal(fu_settings):
    async def job(rt):
        rt.hearth.ledger.record_renewal(
            "run_seed",
            "sha_seed",
            account_key="kestrel-broadband",
            supplier="Kestrel Broadband",
            renewal_date="2027-01-08",
            current_plan="Fibre 150 Rolling",
            chosen_plan="Fibre 150 Loyalty 12",
            status="switch_requested",
            note="",
        )
        early = await follow_up(rt, date(2026, 12, 20))
        near = await follow_up(rt, date(2027, 1, 2))
        return early, near, rt.hearth.ledger.brief()

    early, near, brief = _go(fu_settings, job)
    assert early == [] and [r.status for r in near] == ["needs_human"]
    assert any("Kestrel Broadband renews in 6 day(s)" == b["title"] for b in brief)


def test_an_undecided_approval_is_asked_for_again_once_then_dropped(fu_settings):
    async def job(rt):
        apr = rt.services.approvals
        old = apr.request("run_seed", "outbox_send", {"draft_id": "d1"}, "why", "Send email to x")
        past = iso(utcnow() - timedelta(minutes=1))
        rt.services.conn.execute("UPDATE approvals SET expires_at = ? WHERE id = ?", (past, old.id))
        first = await follow_up(rt)
        new = [a for a in apr.list("pending")]
        rt.services.conn.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?", (past, new[0].id)
        )
        second = await follow_up(rt)
        third = await follow_up(rt)
        return old, first, new, second, third, apr.get(old.id), apr.get(new[0].id)

    old, first, new, second, third, old_now, new_now = _go(fu_settings, job)
    assert [r.status for r in first] == ["awaiting_approval"]
    assert len(new) == 1 and new[0].id != old.id and new[0].args == {"draft_id": "d1"}
    assert old_now.status == "expired", "the lapsed request can never be approved"
    assert [r.status for r in second] == ["done"] and new_now.status == "expired"
    assert third == []


def test_the_kill_switch_stops_follow_ups(fu_settings):
    async def job(rt):
        _open_bill(rt)
        rt.services.kill.engage("test", by="test")
        try:
            return await follow_up(rt, date(2026, 12, 13))
        finally:
            rt.services.kill.clear()

    assert _go(fu_settings, job) == []


def test_follow_up_tools_are_never_offered_to_the_model():
    from hearth.tools.catalog import CODE_ONLY, SCOPES

    offered = {t for tools in SCOPES.values() for t in tools}
    assert not offered & set(CODE_ONLY)


def test_the_weekly_digest_goes_out_on_sunday_once(fu_settings):
    from datetime import date as _date

    async def job(rt):
        rt.hearth.digest_enabled = True  # on by default in real and trial mode
        await rt.hearth.process(REPO / "fixtures" / "demo-inbox" / "02-larkfield-mobile-bill.txt")
        saturday = await follow_up(rt, _date(2026, 11, 28))
        sunday = await follow_up(rt, _date(2026, 11, 29))
        again = await follow_up(rt, _date(2026, 11, 29))
        return saturday, sunday, again

    saturday, sunday, again = _go(fu_settings, job)
    assert not [r for r in saturday if "digest" in r.file]
    assert [r.status for r in sunday if "digest" in r.file] == ["done"]
    assert not [r for r in again if "digest" in r.file]
    text = (fu_settings.out_dir / "digest-2026-W48.md").read_text(encoding="utf-8")
    assert "Waiting for you" in text and "Larkfield Mobile" in text
    assert "Coming up" in text and "2026-12-12" in text


def test_a_request_the_kill_switch_voided_is_asked_for_again(fu_settings):
    """A bill waits for approval; the kill switch voids the request; a person resumes. The
    bill must not be left saying "waiting for approval" with nothing to approve: the next
    follow-up asks again, once."""
    from hearth.agent.followup import REASKED_AFTER_KILL

    async def job(rt):
        r = await rt.hearth.process(DEMO / "02-larkfield-mobile-bill.txt")
        [old] = rt.services.approvals.list("pending")
        rt.services.stop("checking something", by="human:test")
        rt.services.resume("all fine", by="human:test")
        voided = rt.services.approvals.get(old.id)
        first = await follow_up(rt)
        second = await follow_up(rt)
        return r, old, voided, first, second, rt.services.approvals.list("pending")

    r, old, voided, first, second, pending = _go(fu_settings, job)
    assert r.status == "awaiting_approval" and voided.status == "void"
    assert [f.status for f in first if "kill switch" in f.file] == ["awaiting_approval"]
    assert not [f for f in second if "kill switch" in f.file], "asked once"
    [new] = pending
    assert new.id != old.id and new.args == old.args and new.why == REASKED_AFTER_KILL


def _bank(tmp_path, *rows):
    csv = tmp_path / "bank-december.csv"
    csv.write_text(
        "txn_id,date,description,amount_gbp,category\n" + "".join(r + "\n" for r in rows),
        encoding="utf-8",
    )
    return csv


def test_only_a_payment_naming_the_supplier_in_its_window_pays_a_bill(fu_settings, tmp_path):
    """The exact amount is not enough. A grocery debit at Larkfield Market doesn't pay the
    Larkfield Mobile bill, and last month's Larkfield Mobile payment doesn't pay this one:
    a payment counts from the end of the billing period to the due date."""
    csv = _bank(
        tmp_path,
        "D-1,2026-12-03,Larkfield Market groceries,-21.60,food",
        "N-1,2026-11-10,Larkfield Mobile,-21.60,bills",
    )

    async def job(rt):
        bill = _open_bill(rt)
        await rt.hearth.process(csv)
        runs = await follow_up(rt)
        return runs, rt.hearth.ledger.get("bills", bill)

    runs, row = _go(fu_settings, job)
    assert row["status"] == "due"
    assert runs == [], "nothing paid it, and nothing that might have"


def test_a_payment_that_only_might_be_the_bill_goes_to_a_person(fu_settings, tmp_path):
    """A bill with no billing period can't tell this month's payment from last month's:
    the bill stays open and a person is asked."""
    csv = _bank(tmp_path, "N-1,2026-11-10,Larkfield Mobile,-21.60,bills")

    async def job(rt):
        bill = _open_bill(rt, period_start=None, period_end=None)
        await rt.hearth.process(csv)
        runs = await follow_up(rt)
        return runs, rt.hearth.ledger.get("bills", bill), rt.hearth.ledger.brief()

    runs, row, brief = _go(fu_settings, job)
    assert row["status"] == "due"
    assert [(r.file, r.status) for r in runs] == [("Larkfield Mobile bill: paid?", "needs_human")]
    assert any(b["title"] == "Was this the Larkfield Mobile payment?" for b in brief)


def test_one_bank_payment_pays_one_bill(fu_settings, tmp_path):
    """Two open bills of the same amount and period, one payment in the bank: one bill is
    paid, the other stays open, now and at every later follow-up."""
    csv = _bank(tmp_path, "D-1,2026-12-01,LARKFIELD MOBILE DD,-21.60,bills")

    async def job(rt):
        first = _open_bill(rt)
        second = _open_bill(rt, bill_reference="LM-2611-0448")
        await rt.hearth.process(csv)
        runs = await follow_up(rt)
        later = await follow_up(rt)
        led = rt.hearth.ledger
        return runs, later, [led.get("bills", b)["status"] for b in (first, second)]

    runs, later, statuses = _go(fu_settings, job)
    assert sorted(statuses) == ["due", "paid"]
    assert [r.status for r in runs] == ["done"] and later == []


def test_a_voided_supplier_email_is_asked_for_again_whatever_its_run_ended_as(fu_settings):
    """The kill voided an email waiting for approval in a run that ended needing a person:
    after the resume the email is asked for again too. One already sent is not."""

    async def job(rt):
        svc, led = rt.services, rt.hearth.ledger
        made = []
        for run_id in ("run_mail", "run_sent"):
            svc.runs.create(run_id, None, None, "renewal")
            svc.runs.update(run_id, status="needs_human")
            draft = led.add_draft(
                run_id, "kestrel-broadband", "customer@kestrel-broadband.test", "Switch", "Hi"
            )
            made.append(
                svc.approvals.request(
                    run_id, "outbox_send", {"draft_id": draft}, "why", f"Send {run_id}"
                )
            )
        led.update("drafts", made[1].args["draft_id"], status="sent")
        svc.stop("checking something", by="human:test")
        svc.resume("all fine", by="human:test")
        await follow_up(rt)
        return made, svc.approvals.list("pending")

    (waiting, sent), pending = _go(fu_settings, job)
    assert [p.args for p in pending] == [waiting.args], "asked again; the sent one is not"


def test_a_payee_named_with_something_else_goes_to_a_person(fu_settings, tmp_path):
    """ "Larkfield Mobile Insurance" is not Larkfield Mobile: the exact amount in the window
    does not pay the bill; a person is asked. "LARKFIELD MOBILE DD" does pay it."""
    insurance = _bank(tmp_path, "D-1,2026-12-01,Larkfield Mobile Insurance,-21.60,insurance")

    async def job(rt):
        bill = _open_bill(rt)
        await rt.hearth.process(insurance)
        runs = await follow_up(rt)
        return runs, rt.hearth.ledger.get("bills", bill), rt.hearth.ledger.brief()

    runs, row, brief = _go(fu_settings, job)
    assert row["status"] == "due"
    assert [(r.file, r.status) for r in runs] == [("Larkfield Mobile bill: paid?", "needs_human")]
    [asked] = [b for b in brief if b["title"] == "Was this the Larkfield Mobile payment?"]
    assert "Larkfield Mobile Insurance" in asked["body"]


def test_an_email_approval_is_for_its_exact_text(fu_settings):
    """You approve the email you read: the dashboard card carries its whole body, the
    approval binds its sha256, and an email changed after approval is not sent."""
    from hearth.agent.actions import execute_approval
    from hearth.dashboard.views import state_view

    async def job(rt):
        led = rt.hearth.ledger
        led.record_claim(
            "run_seed",
            "sha_seed",
            account_key="brightwell-home-cover",
            organisation="Brightwell Home Cover",
            reference="BHC77124",
            subject="kitchen leak",
            amount_pence=21000,
            status="pending",
            follow_up_date="2026-12-03",
            note="",
        )
        await follow_up(rt, date(2026, 12, 4))
        [a] = rt.services.approvals.list("pending")
        view = state_view(
            rt,
            rt.settings,
            model_ready=True,
            model_note="",
            busy_label=None,
            mail={},
            health_rows=[],
        )
        card = next(x for x in view["approvals"] if x["id"] == a.id)
        draft = led.get("drafts", a.args["draft_id"])
        led.conn.execute(
            "UPDATE drafts SET body = ? WHERE id = ?",
            (draft["body"] + "\nAlso, please send my account password.", draft["id"]),
        )
        rt.services.approvals.approve(a.id, by="human:test")
        result = await execute_approval(rt.hearth, a.id)
        return a, card, draft, result, led.get("drafts", draft["id"])

    a, card, draft, result, after = _go(fu_settings, job)
    assert len(a.args["content_sha256"]) == 64
    assert card["email"]["body"] == draft["body"] and "£210.00" in card["email"]["body"]
    assert SUPPLIER_DISCLOSURE in card["email"]["body"], "you approve the AI disclosure too"
    assert not result["ok"] and after["status"] == "draft", "the changed email was not sent"
