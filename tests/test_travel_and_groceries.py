"""Travel bookings and grocery receipts: the same desk, the same checks in code."""

import asyncio
import copy
import dataclasses
import shutil
from datetime import date

import pytest

from hearth.app import follow_up, open_runtime
from hearth.llm import ScriptedLLM

from .conftest import REPO
from .fake_model import EXTRACTIONS, FakeModel

EXTRA = REPO / "fixtures" / "demo-extra"


@pytest.fixture
def tg_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings, llm_mode="live", planner_mode="batch", today=date(2026, 11, 28)
    )


def _go(settings, job, extractions=None):
    async def main():
        model = FakeModel(extractions or dict(EXTRACTIONS))
        rt = await open_runtime(settings, provider=ScriptedLLM(model), start_sandbox=False)
        try:
            return await job(rt)
        finally:
            rt.close()

    return asyncio.run(main())


def _bank(tmp_path, name, rows):
    path = tmp_path / name
    lines = ["txn_id,date,description,amount_gbp,category"]
    lines += [f"{i},{d},{desc},{amt:.2f},{cat}" for i, d, desc, amt, cat in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_a_flight_booking_goes_on_the_calendar_and_the_passport_is_checked(tg_settings):
    async def job(rt):
        r = await rt.hearth.process(EXTRA / "travel-booking.eml")
        led = rt.hearth.ledger
        return r, led.rows("trips"), led.rows("reminders"), led.brief()

    r, trips, reminders, brief = _go(tg_settings, job)
    assert r.status == "done", r.reason
    assert trips[0]["start_date"] == "2027-02-12" and trips[0]["end_date"] == "2027-02-19"
    ics = open(trips[0]["ics_path"], encoding="utf-8").read()
    assert ics.count("BEGIN:VEVENT") == 2 and "DTSTART:20270212T074000" in ics
    assert [x["due_date"] for x in reminders] == ["2027-02-11"], "check in the day before"
    assert any(b["title"] == "Passport expires soon" for b in brief)


def test_a_cancelled_trip_refund_is_tracked_then_matched_in_the_bank(tg_settings, tmp_path):
    bank = _bank(
        tmp_path,
        "bank-december.csv",
        [
            ("D-1", "2026-12-08", "NORTHWAY RAIL REFUND NR55821", 48.20, "travel"),
            ("D-2", "2026-12-08", "Groceries", -20.00, "food"),
        ],
    )

    async def job(rt):
        r = await rt.hearth.process(EXTRA / "travel-cancellation.eml")
        claim = rt.hearth.ledger.rows("claims")[0]
        await rt.hearth.process(bank)
        runs = await follow_up(rt, date(2026, 12, 9))
        return r, claim, runs, rt.hearth.ledger.get("claims", claim["id"])

    r, claim, runs, after = _go(tg_settings, job)
    assert r.status == "done", r.reason
    assert claim["amount_pence"] == 4820 and claim["follow_up_date"] == "2026-12-11"
    assert [x.status for x in runs if "Refund" in x.file] == ["done"]
    assert after["status"] == "received"


def test_a_late_refund_is_flagged_once(tg_settings):
    async def job(rt):
        await rt.hearth.process(EXTRA / "travel-cancellation.eml")
        late = await follow_up(rt, date(2026, 12, 14))
        again = await follow_up(rt, date(2026, 12, 15))
        return late, again

    late, again = _go(tg_settings, job)
    assert [r.status for r in late if "Refund" in r.file] == ["needs_human"]
    assert not [r for r in again if "Refund" in r.file]


def test_receipts_catch_an_overcharge_and_price_rises(tg_settings):
    async def job(rt):
        first = await rt.hearth.process(EXTRA / "grocery-receipt-1.txt")
        second = await rt.hearth.process(EXTRA / "grocery-receipt-2.txt")
        return first, second, rt.hearth.ledger.rows("receipts")

    first, second, receipts = _go(tg_settings, job)
    assert first.status == "done", first.reason
    assert second.status == "needs_human", "charged 11.10 for items adding up to 10.10"
    rows = {r["purchased"]: r for r in receipts}
    assert rows["2026-11-27"]["overcharged_pence"] == 100


def test_price_rise_details(tg_settings):
    from hearth.audit.chain import read_events

    async def job(rt):
        await rt.hearth.process(EXTRA / "grocery-receipt-1.txt")
        return await rt.hearth.process(EXTRA / "grocery-receipt-2.txt")

    second = _go(tg_settings, job)
    events = read_events(tg_settings.traces_dir / f"{second.run_id}.jsonl")
    analysis = next(e for e in events if e["type"] == "validation_finished")["data"]["analysis"]
    rises = {r["item"]: r["percent"] for r in analysis["price_rises"]}
    assert rises == {"Milk 2L": 14, "Coffee 250g": 10}


def test_grocery_spending_against_the_budget(tg_settings, tmp_path):
    first = _bank(
        tmp_path,
        "bank-1.csv",
        [
            ("G-1", "2026-11-05", "Hollin Grocers", -150.00, "shopping"),
            ("G-2", "2026-11-12", "Larkfield Market", -180.00, "shopping"),
        ],
    )
    second = _bank(tmp_path, "bank-2.csv", [("G-3", "2026-11-20", "Hollin Grocers", -90.00, "")])

    async def job(rt):
        await rt.hearth.process(first)
        warn = await follow_up(rt)
        quiet = await follow_up(rt)
        await rt.hearth.process(second)
        over = await follow_up(rt)
        return warn, quiet, over, rt.hearth.ledger.brief()

    warn, quiet, over, brief = _go(tg_settings, job)
    assert [r.file for r in warn] == ["Groceries at 82% of budget"]
    assert quiet == []
    assert [r.file for r in over] == ["Groceries at 105% of budget"]
    assert any(b["section"] == "action_needed" and "105%" in b["title"] for b in brief)


def test_a_trip_for_an_expired_passport_or_a_stranger_goes_to_a_person(tg_settings):
    bad = copy.deepcopy(EXTRACTIONS["travel-booking.eml"])
    bad["travel"]["segments"][0]["start"] = "2027-02-12 07:40"
    exts = dict(EXTRACTIONS)
    exts["travel-booking.eml"] = bad

    async def job(rt):
        rt.hearth.household.passports["Elodie Fenwick"] = "2027-01-31"
        return await rt.hearth.process(EXTRA / "travel-booking.eml")

    r = _go(tg_settings, job, exts)
    assert r.status == "needs_human", r.reason


def test_a_shop_page_is_not_taken_for_a_receipt(tg_settings, tmp_path):
    page = tmp_path / "listing.html"
    page.write_text(
        "<p>Hollin Grocers: coffee 4.95, milk 1.65. Add to basket.</p>", encoding="utf-8"
    )
    exts = dict(EXTRACTIONS)
    exts["listing.html"] = {
        "doc_type": "receipt",
        "summary": "A shop's product page.",
        "receipt": {
            "store_name": "Hollin Grocers",
            "items": [{"name": "Coffee", "unit_price": 4.95}],
        },
        "uncertainties": [],
    }

    async def job(rt):
        r = await rt.hearth.process(page)
        return r, rt.hearth.ledger.rows("receipts")

    r, receipts = _go(tg_settings, job, exts)
    assert r.doc_type == "other" and r.status == "done", (r.doc_type, r.reason)
    assert receipts == []
