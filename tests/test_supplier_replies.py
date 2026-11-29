"""Closing the loop: a supplier's reply settles the switch Hearth asked for, or goes to
the household when anything about it is off."""

import asyncio
import dataclasses
import shutil
from datetime import date

import pytest

from hearth.app import follow_up, open_runtime
from hearth.llm import ScriptedLLM

from .conftest import REPO
from .fake_model import EXTRACTIONS, FakeModel


def _reply(**over):
    facts = {
        "supplier_name": "Kestrel Broadband",
        "account_reference": "KB-300417",
        "confirms_switch": True,
        "refuses_switch": None,
        "plan_name": "Fibre 150 Loyalty 12",
        "effective_date": "2027-01-08",
    }
    facts.update(over)
    return {
        "doc_type": "supplier_reply",
        "summary": "Kestrel Broadband replying about a plan change.",
        "reply": facts,
        "renewal": None,
        "bill": None,
        "call": None,
        "uncertainties": [],
    }


def _eml(tmp_path, name, sender="customer@kestrel-broadband.test", auth=None):
    """A reply. `auth`: the Authentication-Results your own mail server (Gmail) added."""
    path = tmp_path / name
    head = f"Authentication-Results: mx.google.com; {auth}\r\n" if auth else ""
    path.write_bytes(
        (
            head + f"From: Kestrel Broadband <{sender}>\r\nTo: me@example.test\r\n"
            "Subject: Re: Please move my account to Fibre 150 Loyalty 12\r\n\r\n"
            "Thank you. Your account KB-300417 moves to Fibre 150 Loyalty 12 on 8 January"
            " 2027.\r\n"
        ).encode()
    )
    return path


VOUCHED = "dkim=pass header.d=kestrel-broadband.test; spf=pass smtp.mailfrom=kestrel-broadband.test"


@pytest.fixture
def r_settings(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    return dataclasses.replace(
        settings, llm_mode="live", planner_mode="batch", today=date(2026, 12, 2)
    )


@pytest.fixture
def real_r_settings(r_settings, home):
    """Real mode, reading Gmail: your own mail server's Authentication-Results count."""
    private = home / "private" / "household"
    shutil.copytree(REPO / "fixtures" / "household", private)
    return dataclasses.replace(
        r_settings,
        hearth_mode="real",
        household_dir=private,
        household_email="me@example.test",
        imap_host="imap.gmail.com",
    )


def _run(settings, model, *docs, request=True, then=None):
    async def main():
        rt = await open_runtime(settings, provider=ScriptedLLM(model), start_sandbox=False)
        try:
            rid = None
            if request:
                rid = rt.hearth.ledger.record_renewal(
                    "run_seed",
                    "sha_seed",
                    account_key="kestrel-broadband",
                    supplier="Kestrel Broadband",
                    renewal_date="2027-01-08",
                    current_plan="Fibre 150 Rolling",
                    chosen_plan="Fibre 150 Loyalty 12",
                    status="switch_requested",
                    note="asked by email",
                )
            results = [await rt.hearth.process(d) for d in docs]
            extra = await then(rt) if then else None
            row = rt.hearth.ledger.get("renewals", rid) if rid else None
            return results, row, extra
        finally:
            rt.close()

    return asyncio.run(main())


def test_a_confirmation_from_the_supplier_settles_the_switch(real_r_settings, tmp_path):
    """Your mail server checked it: DKIM signed by the supplier's own domain."""
    doc = _eml(tmp_path, "reply-confirmed.eml", auth=VOUCHED)
    model = FakeModel({**EXTRACTIONS, doc.name: _reply()})

    async def week_before(rt):
        return await follow_up(rt, date(2027, 1, 2))

    [r], row, later = _run(real_r_settings, model, doc, then=week_before)
    assert r.status == "done", r.reason
    assert row["status"] == "switched" and "Supplier:" in row["note"]
    assert later == [], "a confirmed switch is no longer flagged before the renewal"


def test_in_the_sandbox_a_reply_is_only_a_file_and_settles_nothing(r_settings, tmp_path):
    """The From: line is the supplier's and nothing else is off, but no mail server
    vouched for it (an email in the sandbox is a file anyone can drop in): a person checks
    it, and the switch stays open with its renewal reminder."""
    doc = _eml(tmp_path, "reply-sandbox.eml")
    model = FakeModel({**EXTRACTIONS, doc.name: _reply()})
    [r], row, _ = _run(r_settings, model, doc)
    assert r.status == "needs_human", r.reason
    assert row["status"] == "switch_requested", "nothing settled"


@pytest.mark.parametrize(
    "auth",
    [None, "dkim=pass header.d=evil.example; spf=pass smtp.mailfrom=evil.example"],
    ids=["unsigned", "signed-by-someone-else"],
)
def test_a_reply_your_server_did_not_vouch_for_settles_nothing(real_r_settings, tmp_path, auth):
    doc = _eml(tmp_path, "reply-not-vouched.eml", auth=auth)
    model = FakeModel({**EXTRACTIONS, doc.name: _reply()})
    [r], row, _ = _run(real_r_settings, model, doc)
    assert r.status == "needs_human", r.reason
    assert row["status"] == "switch_requested", "nothing settled"


@pytest.mark.parametrize(
    ("name", "facts", "sender", "why"),
    [
        ("reply-stranger.eml", {}, "support@kestrel-broadband-help.test", "sender"),
        ("reply-other-plan.eml", {"plan_name": "Fibre 70 Saver 12"}, None, "plan"),
        ("reply-unclear.eml", {"confirms_switch": None}, None, "unclear"),
    ],
)
def test_anything_off_goes_to_the_household_and_changes_nothing(
    r_settings, tmp_path, name, facts, sender, why
):
    doc = _eml(tmp_path, name, sender or "customer@kestrel-broadband.test")
    model = FakeModel({**EXTRACTIONS, doc.name: _reply(**facts)})
    [r], row, _ = _run(r_settings, model, doc)
    assert r.status == "needs_human", (why, r.reason)
    assert row["status"] == "switch_requested", why


def test_a_refusal_is_recorded_and_handed_over(real_r_settings, tmp_path):
    doc = _eml(tmp_path, "reply-refused.eml", auth=VOUCHED)
    model = FakeModel({**EXTRACTIONS, doc.name: _reply(confirms_switch=None, refuses_switch=True)})
    [r], row, _ = _run(real_r_settings, model, doc)
    assert r.status == "needs_human" and row["status"] == "refused"


def test_a_reply_with_nothing_open_is_just_filed(real_r_settings, tmp_path):
    doc = _eml(tmp_path, "reply-nothing-open.eml", auth=VOUCHED)
    model = FakeModel({**EXTRACTIONS, doc.name: _reply()})
    [r], _, _ = _run(real_r_settings, model, doc, request=False)
    assert r.status == "done", r.reason


class FooledPlanner(FakeModel):
    """Believes every reply confirms the switch."""

    def batch_plan(self, case, revision):
        from .fake_model import step

        return {
            "steps": [
                step("ledger_settle_switch", outcome="switched", note="they said yes"),
                step("brief_add", section="done", severity="info", title="Done", body="Switched."),
            ],
            "outcome": "done",
            "summary": "switched",
        }


def test_code_refuses_a_settlement_the_reply_does_not_support(r_settings, tmp_path):
    doc = _eml(tmp_path, "reply-forged.eml", sender="customer@kestrel-broadband.evil.test")
    model = FooledPlanner({**EXTRACTIONS, doc.name: _reply()})
    [r], row, _ = _run(r_settings, model, doc)
    assert row["status"] == "switch_requested", "a forged confirmation changes nothing"
    assert r.status == "needs_human", r.reason


def test_a_reply_whose_origin_is_not_certain_settles_nothing(r_settings, tmp_path):
    """The From: domain is the supplier's, but replies would go elsewhere: the origin
    check fails, so the switch is not marked done and its renewal reminder stays. (In real
    and trial mode the same check also needs your mail server's authentication.)"""
    doc = tmp_path / "reply-spoofed.eml"
    crlf = b"\r\n"
    doc.write_bytes(
        crlf.join(
            [
                b"From: Kestrel Broadband <customer@kestrel-broadband.test>",
                b"Reply-To: help@kestrel-support.example",
                b"To: me@example.test",
                b"Subject: Re: Please move my account to Fibre 150 Loyalty 12",
                b"",
                b"Thank you. Your account KB-300417 moves to Fibre 150 Loyalty 12 on 8 January"
                b" 2027.",
                b"",
            ]
        )
    )
    model = FakeModel({**EXTRACTIONS, doc.name: _reply()})
    [r], row, _ = _run(r_settings, model, doc)
    assert r.status == "needs_human", r.reason
    assert row["status"] == "switch_requested", "nothing settled"
