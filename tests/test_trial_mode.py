"""Trial mode: real-mode Hearth with no personal account. Hearth's own mail code, unchanged,
talks real IMAP and SMTP to a local test server; nothing leaves the machine."""

import asyncio
import copy
import dataclasses
import email
import shutil
import socket
from datetime import date
from email.policy import default as default_policy
from types import SimpleNamespace

from hearth.agent.actions import execute_approval
from hearth.app import check_mail, open_runtime, process_all
from hearth.config import TRIAL_ADDRESS, TRIAL_PASSWORD, load_settings
from hearth.connectors.mail import Mailbox, Mailer
from hearth.household import Household
from hearth.llm import ScriptedLLM
from hearth.runtime import db
from hearth_sandbox.mailserver import TestMailServer

from .conftest import REPO
from .fake_model import EXTRACTIONS, FakeModel

HOUSEHOLD = Household.load(REPO / "fixtures" / "household")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _log(server) -> str:
    return (server.store.root / "commands.log").read_text(encoding="utf-8")


def test_trial_settings_never_touch_your_own_setup(home, monkeypatch):
    monkeypatch.setenv("HEARTH_MODE", "trial")
    monkeypatch.setenv("HEARTH_IMAP_USER", "me@gmail.example")
    monkeypatch.setenv("HEARTH_HOUSEHOLD_DIR", "private/household")
    s = load_settings(home)
    assert s.trial and s.real, "trial runs the real-mode code"
    assert s.household_path == home / "fixtures" / "household", "the fictional household"
    assert s.state_dir == home / "private" / "trial", "apart from your real records"
    assert s.imap_host == s.smtp_host == "127.0.0.1" and s.imap_user == TRIAL_ADDRESS
    assert s.mail_ready and s.smtp_ready


def test_hearths_mail_code_works_against_a_real_imap_and_smtp_server(tmp_path):
    imap, smtp = _port(), _port()
    server = TestMailServer(tmp_path / "mail", imap, smtp, TRIAL_ADDRESS, TRIAL_PASSWORD)
    for eml in sorted((REPO / "fixtures" / "trial-mail").glob("*.eml")):
        server.store.add(eml.read_bytes(), eml.name, genuine=True)
    assert server.start()
    try:
        settings = SimpleNamespace(
            mail_ready=True,
            imap_host="127.0.0.1",
            imap_port=imap,
            imap_user=TRIAL_ADDRESS,
            imap_password=TRIAL_PASSWORD,
            imap_folder="INBOX",
            smtp_ready=True,
            smtp_host="127.0.0.1",
            smtp_port=smtp,
            smtp_user=TRIAL_ADDRESS,
            smtp_password=TRIAL_PASSWORD,
            household_email=TRIAL_ADDRESS,
        )
        report = Mailbox(settings, HOUSEHOLD, tmp_path / "state.json").fetch(tmp_path / "inbox")
        assert report.checked == 4 and report.skipped == 1
        assert len(report.saved) == 3
        assert not any("Dinner" in p.name for p in report.saved), "private mail is never saved"

        mailer = Mailer(settings, HOUSEHOLD, db.connect(tmp_path / "m.db"))
        asyncio.run(mailer.send(TRIAL_ADDRESS, "Hello", "to the household"))
        sent = list(server.store.sent.glob("*.eml"))
        assert len(sent) == 1
        msg = email.message_from_bytes(sent[0].read_bytes(), policy=default_policy)
        assert msg["To"] == TRIAL_ADDRESS and msg["Subject"] == "Hello"
    finally:
        server.stop()
    log = _log(server)
    assert "EXAMINE INBOX" in log, "the folder is opened read-only"
    assert "BODY.PEEK" in log and "SELECT" not in log
    for change in ("STORE", "COPY", "MOVE", "EXPUNGE", "APPEND", "DELETE"):
        assert f" {change} " not in log, f"Hearth never sent {change}"
    assert TRIAL_PASSWORD not in log


LARKFIELD_RENEWAL = {
    "doc_type": "renewal_offer",
    "summary": "Larkfield Mobile renewal options.",
    "renewal": {
        "supplier_name": "Larkfield Mobile",
        "account_reference": "LM-889201",
        "service_kind": "phone",
        "renewal_date": "2027-01-15",
        "current_plan_name": None,
        "currency": "GBP",
        "plans": [
            {"name": "Unlimited Flex", "monthly_price": 24.0, "contract_months": 0},
            {"name": "Unlimited 12", "monthly_price": 18.0, "contract_months": 12},
        ],
    },
    "bill": None,
    "call": None,
    "uncertainties": [],
}


def test_trial_mode_end_to_end_with_no_account(home, monkeypatch):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    monkeypatch.setenv("HEARTH_MODE", "trial")
    monkeypatch.setenv("HEARTH_TRIAL_IMAP_PORT", str(_port()))
    monkeypatch.setenv("HEARTH_TRIAL_SMTP_PORT", str(_port()))
    settings = dataclasses.replace(
        load_settings(home),
        llm_mode="live",
        planner_mode="batch",
        today=date(2026, 11, 28),
        approval_secret="test-approval-secret-not-real-0123456789",
    )
    model = FakeModel(dict(EXTRACTIONS))

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(model))
        try:
            assert rt.sandbox is None and rt.mailserver is not None
            report = await check_mail(rt)
            for p in report.saved:
                if "Kestrel" in p.name:
                    model.extractions[p.name] = EXTRACTIONS["01-kestrel-broadband-renewal.eml"]
                elif "bill" in p.name:
                    model.extractions[p.name] = copy.deepcopy(
                        EXTRACTIONS["02-larkfield-mobile-bill.txt"]
                    )
                else:
                    model.extractions[p.name] = LARKFIELD_RENEWAL
            results = await process_all(rt, report.saved)
            notes = len(list(rt.mailserver.store.sent.glob("*.eml")))
            switch = next(
                a for a in rt.services.approvals.list("pending") if a.tool == "outbox_send"
            )
            rt.services.approvals.approve(switch.id, by="test")
            done = await execute_approval(rt.hearth, switch.id)
            return report, results, notes, done, rt.mailserver, rt.hearth.questions.pending()
        finally:
            rt.close()

    report, results, notes, done, server, questions = asyncio.run(go())
    assert (report.checked, len(report.saved), report.skipped) == (4, 3, 1)
    by_status = sorted(r.status for r in results)
    assert by_status == ["awaiting_answer", "awaiting_approval", "done"], by_status
    assert [q["kind"] for q in questions] == ["which_current_plan"]
    assert notes >= 2, "the household was emailed what needs them"
    assert done["ok"], done
    sent = [
        email.message_from_bytes(p.read_bytes(), policy=default_policy)
        for p in sorted(server.store.sent.glob("*.eml"))
    ]
    assert {m["To"] for m in sent} == {TRIAL_ADDRESS, "customer@kestrel-broadband.test"}
    assert any(a.get_filename().endswith(".ics") for m in sent for a in m.iter_attachments()), (
        "reminders arrive as calendar invites"
    )
    assert (settings.home / "private" / "trial" / "traces").is_dir()
    assert not any((settings.home / "traces").glob("*.jsonl")), "trial runs stay private"


def test_the_trial_server_stamps_its_own_authentication_results():
    """Like a real receiving server: a header in the file that claims to be the trial
    server's is removed, and the server adds its own. Only the sample emails (or a file
    added with --genuine) pass; a spoofed one does not, whatever it says about itself."""
    from hearth.config import TRIAL_AUTH_SERVER
    from hearth.intake.eml import parse_eml
    from hearth_sandbox.mailserver import AUTHSERV_ID, stamp

    assert AUTHSERV_ID == TRIAL_AUTH_SERVER
    sample = (REPO / "fixtures" / "trial-mail" / "02-larkfield-bill.eml").read_bytes()
    assert stamp(sample, genuine=True) == sample, "the sample emails keep their exact bytes"
    forged = parse_eml(stamp(sample, genuine=False))
    assert forged.auth_server == AUTHSERV_ID and forged.auth.get("dkim") == "none"
    assert sample.count(b"Authentication-Results") == 1
    assert stamp(sample, genuine=False).count(b"Authentication-Results") == 1


def test_doctor_signs_in_so_a_wrong_app_password_shows_up_there(tmp_path):
    """`hearth doctor` used to check only that the password was set, and showed green while
    Gmail refused it. It now signs in and straight back out, reading and sending nothing."""
    from hearth.connectors.mail import sign_in_problem

    imap, smtp = _port(), _port()
    server = TestMailServer(tmp_path / "mail", imap, smtp, TRIAL_ADDRESS, TRIAL_PASSWORD)
    for eml in sorted((REPO / "fixtures" / "trial-mail").glob("*.eml")):
        server.store.add(eml.read_bytes(), eml.name, genuine=True)
    assert server.start()
    try:
        good = SimpleNamespace(
            imap_host="127.0.0.1",
            imap_port=imap,
            imap_user=TRIAL_ADDRESS,
            imap_password=TRIAL_PASSWORD,
            smtp_host="127.0.0.1",
            smtp_port=smtp,
            smtp_user=TRIAL_ADDRESS,
            smtp_password=TRIAL_PASSWORD,
        )
        assert sign_in_problem(good, "imap") is None
        assert sign_in_problem(good, "smtp") is None
        bad = SimpleNamespace(**{**vars(good), "imap_password": "x", "smtp_password": "x"})
        assert "sign-in refused" in (sign_in_problem(bad, "imap") or "")
        assert "sign-in refused" in (sign_in_problem(bad, "smtp") or "")
        log = _log(server)
        assert "LOGIN" in log and "AUTH" in log
        for read in ("SELECT", "EXAMINE", "FETCH", "SEARCH", "MAIL FROM", "DATA"):
            assert read not in log, f"doctor only signs in: no {read}"
        assert not list(server.store.sent.glob("*.eml")), "nothing sent"
    finally:
        server.stop()
    closed = SimpleNamespace(**{**vars(good), "imap_port": _port()})
    assert "could not reach" in (sign_in_problem(closed, "imap") or "")
