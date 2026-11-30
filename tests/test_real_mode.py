"""Real mode: your own household, your own mailbox, real email. No network in these tests:
IMAP and SMTP are replaced by fakes that record exactly what Hearth asked them to do."""

import asyncio
import dataclasses
import shutil
import sqlite3
from datetime import date
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from hearth.agent.actions import execute_approval
from hearth.app import SetupNeeded, open_runtime
from hearth.audit.chain import verify_file
from hearth.cli import app as cli_app
from hearth.config import load_settings
from hearth.connectors.mail import Mailbox, Mailer, MailError, is_relevant
from hearth.disclosure import SUPPLIER_DISCLOSURE, with_disclosure
from hearth.household import Household
from hearth.llm import ScriptedLLM
from hearth.runtime import db
from hearth.tools.catalog import SANDBOX_ONLY, scope_for

from .conftest import REPO
from .fake_model import FakeModel

DEMO = REPO / "fixtures" / "demo-inbox"
HOUSEHOLD = Household.load(REPO / "fixtures" / "household")


# --- reading the mailbox --------------------------------------------------------------------


def _mail(sender: str, subject: str, body: str = "Hello") -> bytes:
    return f"From: {sender}\r\nTo: me@example.test\r\nSubject: {subject}\r\n\r\n{body}\r\n".encode()


class FakeIMAP:
    """Records every command. Answers like an IMAP server would."""

    def __init__(self, messages: dict[int, bytes]):
        self.messages = messages
        self.commands: list[tuple] = []

    def login(self, user, password):
        self.commands.append(("login", user))
        return "OK", [b"logged in"]

    def select(self, folder, readonly=False):
        self.commands.append(("select", folder, readonly))
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, command, *args):
        self.commands.append(("uid", command, *args))
        if command == "search":
            criteria = args[-1]
            if criteria.startswith("UID "):
                low = int(criteria.split()[1].split(":")[0])
                # IMAP quirk: "n:*" always includes the highest UID, even below n
                found = [u for u in self.messages if u >= low] or [max(self.messages)]
            else:
                found = list(self.messages)
            return "OK", [" ".join(map(str, found)).encode()]
        if command == "fetch":
            uid, what = int(args[0]), args[1]
            raw = self.messages[uid]
            if "HEADER.FIELDS" in what:
                raw = raw.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
            return "OK", [(f"{uid} (UID {uid} BODY[] {{{len(raw)}}}".encode(), raw), b")"]
        raise AssertionError(f"Hearth sent an unexpected IMAP command: {command}")

    def logout(self):
        self.commands.append(("logout",))


def _mailbox_settings():
    return SimpleNamespace(
        mail_ready=True,
        imap_user="me@example.test",
        imap_password="app-password-not-real",
        imap_folder="INBOX",
        imap_host="imap.example.test",
    )


def test_mailbox_reads_only_bills_and_never_changes_the_mailbox(tmp_path):
    imap = FakeIMAP(
        {
            1: _mail("Larkfield Billing <billing@larkfield-mobile.test>", "Your account"),
            2: _mail("A friend <friend@example.test>", "Dinner on Friday?", "private"),
            3: _mail("noreply@payments.example.test", "Your electricity bill is ready"),
        }
    )
    box = Mailbox(_mailbox_settings(), HOUSEHOLD, tmp_path / "state.json", connect=lambda: imap)
    report = box.fetch(tmp_path / "inbox")

    assert report.checked == 3 and report.skipped == 1
    assert sorted(p.name.split("-")[1] for p in report.saved) == ["1", "3"]
    assert ("select", "INBOX", True) in imap.commands, "the folder must be opened read-only"
    fetches = [c for c in imap.commands if c[:2] == ("uid", "fetch")]
    assert all("PEEK" in c[3] for c in fetches), "PEEK keeps messages unread"
    bodies = [c[2] for c in fetches if "HEADER" not in c[3]]
    assert bodies == ["1", "3"], "the private email's body was never downloaded"
    assert not {c[1] for c in imap.commands if c[0] == "uid"} - {"search", "fetch"}
    assert "private" not in "".join(p.read_text() for p in report.saved)

    # The next check starts after the last message seen, and nothing is saved twice.
    again = box.fetch(tmp_path / "inbox")
    assert again.saved == [] and again.checked == 0
    assert ("uid", "search", None, "UID 4:*") in imap.commands


def test_relevance_uses_registered_supplier_domains_and_bill_words():
    assert is_relevant("x@sub.kestrel-broadband.test", "hello", HOUSEHOLD)
    assert is_relevant("x@anywhere.test", "Policy renewal notice", HOUSEHOLD)
    assert is_relevant("x@anywhere.test", "Lunch?", HOUSEHOLD) is None
    assert is_relevant("x@kestrel-broadband.test.evil.test", "hi", HOUSEHOLD) is None
    me = "me@example.test"
    assert is_relevant(f"Me <{me}>", "Fwd: your account", HOUSEHOLD, own=me) == "forwarded by you"
    assert is_relevant(f"Me <{me}>", "FW: hello", HOUSEHOLD, own=me) == "forwarded by you"
    assert is_relevant(f"Me <{me}>", "dinner plans", HOUSEHOLD, own=me) is None
    assert is_relevant("x@anywhere.test", "Fwd: hello", HOUSEHOLD, own=me) is None


def test_mailbox_needs_credentials(tmp_path):
    settings = _mailbox_settings()
    settings.mail_ready = False
    with pytest.raises(MailError):
        Mailbox(settings, HOUSEHOLD, tmp_path / "s.json", connect=lambda: None).fetch(tmp_path)


# --- sending ----------------------------------------------------------------------------------


def _mailer(tmp_path, sent, cap=10):
    settings = SimpleNamespace(household_email="me@example.test", smtp_user="me@example.test")
    conn: sqlite3.Connection = db.connect(tmp_path / "mail.db")
    return Mailer(settings, HOUSEHOLD, conn, max_per_day=cap, send=sent.append)


def test_mailer_only_writes_to_the_household_and_its_suppliers(tmp_path):
    sent = []
    mailer = _mailer(tmp_path, sent)
    asyncio.run(mailer.send("me@example.test", "Hi", "to me"))
    asyncio.run(mailer.send("Customer@Kestrel-Broadband.test", "Plan", with_disclosure("Hi")))
    with pytest.raises(MailError, match="not the household"):
        asyncio.run(mailer.send("attacker@example.test", "Hi", "exfiltrate"))
    assert [m["To"] for m in sent] == ["me@example.test", "customer@kestrel-broadband.test"]


def test_a_supplier_email_always_says_an_ai_agent_wrote_it(tmp_path):
    """Hearth never writes to a supplier as if a person sent it: every draft gets the AI
    disclosure when it is made, and the mailer refuses a supplier email without it."""
    sent = []
    mailer = _mailer(tmp_path, sent)
    with pytest.raises(MailError, match="AI agent"):
        asyncio.run(mailer.send("customer@kestrel-broadband.test", "Plan", "Regards, Elodie"))
    assert sent == []
    asyncio.run(mailer.send("customer@kestrel-broadband.test", "Plan", with_disclosure("Hi")))
    assert SUPPLIER_DISCLOSURE in sent[0].get_content()
    assert with_disclosure(with_disclosure("Hi")).count(SUPPLIER_DISCLOSURE) == 1
    to_me = asyncio.run(mailer.send("me@example.test", "Hi", "x")) and sent[-1].get_content()
    assert "your household admin agent" in to_me, "the household's own emails say so to you"


def test_mailer_has_a_daily_cap(tmp_path):
    sent = []
    mailer = _mailer(tmp_path, sent, cap=2)
    for _ in range(2):
        asyncio.run(mailer.send("me@example.test", "Hi", "x"))
    with pytest.raises(MailError, match="daily email limit"):
        asyncio.run(mailer.send("me@example.test", "Hi", "x"))
    assert len(sent) == 2


# --- the agent in real mode -------------------------------------------------------------------


def test_real_mode_never_offers_portal_or_payment_tools():
    for doc_type in ("renewal_offer", "bill", "call_note", "bank_statement", "other"):
        assert not set(scope_for(doc_type, True, real=True)) & SANDBOX_ONLY
    assert "request_send_approval" in scope_for("renewal_offer", True, real=True)


def test_real_mode_ignores_a_pinned_date_and_never_uses_the_fictional_household(home, monkeypatch):
    monkeypatch.setenv("HEARTH_MODE", "real")
    monkeypatch.setenv("HEARTH_TODAY", "2020-01-01")
    s = load_settings(home)
    assert s.real and s.today is None
    assert s.household_path == home / "private" / "household"
    # Real runs, ledger and outputs never land in the committed traces/ or out/.
    assert s.traces_dir == home / "private" / "traces"
    assert s.out_dir == home / "private" / "out"
    assert s.mail_state_path.is_relative_to(home / "private")
    with pytest.raises(SetupNeeded, match="hearth setup"):
        asyncio.run(open_runtime(s, provider=ScriptedLLM(FakeModel())))


@pytest.mark.parametrize("mode", ["sandbox", "trial"])
def test_the_sandbox_never_uses_your_own_household(home, monkeypatch, mode):
    """`hearth setup` writes HEARTH_HOUSEHOLD_DIR=private/household for real mode. Switched
    to the sandbox (to record a demo), Hearth still uses the fictional household: your
    names and accounts never appear against fake suppliers."""
    monkeypatch.setenv("HEARTH_MODE", mode)
    monkeypatch.setenv("HEARTH_HOUSEHOLD_DIR", "private/household")
    assert load_settings(home).household_path == home / "fixtures" / "household"
    monkeypatch.setenv("HEARTH_MODE", "real")
    assert load_settings(home).household_path == home / "private" / "household"


@pytest.fixture
def real_settings(settings, home, monkeypatch):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    private = home / "private" / "household"
    # The profile still says portal = true and pay_by_bank = true: real mode must ignore that.
    shutil.copytree(REPO / "fixtures" / "household", private)
    sent: list = []
    monkeypatch.setattr(Mailer, "_smtp_send", lambda self, msg: sent.append(msg))
    s = dataclasses.replace(
        settings,
        llm_mode="live",
        planner_mode="batch",
        today=date(2026, 11, 28),
        hearth_mode="real",
        household_dir=private,
        household_email="me@example.test",
        smtp_user="me@example.test",
        smtp_password="app-password-not-real-0123",
    )
    return s, sent


def test_real_renewal_drafts_a_switch_email_and_tells_the_household(real_settings):
    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            assert rt.sandbox is None, "real mode never starts the sandbox"
            r = await rt.hearth.process(DEMO / "01-kestrel-broadband-renewal.eml")
            pending = rt.services.approvals.list("pending")
            notified = list(sent)
            rt.services.approvals.approve(pending[0].id, by="test")
            result = await execute_approval(rt.hearth, pending[0].id)
            drafts = rt.hearth.ledger.rows("drafts")
            return rt, r, pending, notified, result, drafts
        finally:
            rt.close()

    rt, r, pending, notified, result, drafts = asyncio.run(go())
    assert r.status == "awaiting_approval", r.reason
    assert [a.tool for a in pending] == ["outbox_send"], "no portal switch in real mode"
    assert "customer@kestrel-broadband.test" in pending[0].display

    # Before any approval, only the household itself was emailed, with a calendar invite.
    assert [m["To"] for m in notified] == ["me@example.test"]
    note = notified[0]
    assert note["Subject"].startswith("Hearth: ")
    text = note.get_body(("plain",)).get_content()
    assert "Waiting for your approval" in text and "Fibre 150 Loyalty 12" in text
    assert [a.get_filename()[-4:] for a in note.iter_attachments()] == [".ics"]

    # After approval, exactly the approved email went to the supplier.
    assert result["ok"], result
    assert [m["To"] for m in sent] == ["me@example.test", "customer@kestrel-broadband.test"]
    assert sent[1]["Subject"] == "Please move my account to Fibre 150 Loyalty 12"
    assert [d["status"] for d in drafts] == ["sent"]
    assert verify_file(settings.traces_dir / f"{r.run_id}.jsonl").ok


def test_real_bill_is_never_paid_only_reminded(real_settings):
    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            r = await rt.hearth.process(DEMO / "02-larkfield-mobile-bill.txt")
            return r, rt.services.approvals.list()
        finally:
            rt.close()

    r, approvals = asyncio.run(go())
    assert r.status == "done", r.reason
    assert approvals == [], "nothing to approve: real mode never pays"
    assert [m["To"] for m in sent] == ["me@example.test"]
    assert "2026-12-09" in sent[0].get_body(("plain",)).get_content()


def test_sandbox_mode_does_not_email_anyone(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    s = dataclasses.replace(settings, planner_mode="batch", today=date(2026, 11, 28))
    assert not s.real

    async def go():
        rt = await open_runtime(s, provider=ScriptedLLM(FakeModel()), start_sandbox=False)
        try:
            return rt.hearth.mailer
        finally:
            rt.close()

    assert asyncio.run(go()) is None


# --- hearth setup ----------------------------------------------------------------------------


def test_setup_writes_a_private_profile_and_turns_real_mode_on(home):
    answers = "\n".join(
        [
            "Test home",  # household name
            "Asha, Ravi",  # members
            "INR",  # currency
            "y",  # add an account
            "Tata Power",
            "energy",
            "TP-123",
            "billing@tatapower.test",
            "",  # current plan
            "billdesk.test",  # other sender domains
            "n",  # no more accounts
            "me@example.test",
            "",  # IMAP server (default)
            "",  # SMTP server (default)
            "",  # app password: add it later
        ]
    )
    result = CliRunner().invoke(
        cli_app, ["setup"], input=answers + "\n", env={"HEARTH_HOME": str(home)}
    )
    assert result.exit_code == 0, result.output
    hh = Household.load(home / "private" / "household")
    assert hh.name == "Test home" and hh.currency == "INR" and hh.members == ["Asha", "Ravi"]
    assert hh.accounts[0].key == "tata-power" and hh.accounts[0].account == "TP-123"
    assert hh.contact_domains() == {"tatapower.test", "billdesk.test"}
    env = (home / ".env").read_text(encoding="utf-8")
    assert "HEARTH_MODE=real" in env and "HEARTH_HOUSEHOLD_DIR=private/household" in env
    assert "HEARTH_IMAP_USER=me@example.test" in env
    assert "HEARTH_IMAP_HOST=imap.example.test" in env


def test_an_app_password_added_later_is_picked_up_without_a_restart(real_settings):
    settings, _ = real_settings
    settings = dataclasses.replace(
        settings, imap_user="me@example.test", imap_password=None, smtp_password=None
    )
    (settings.home / ".env").write_text("HEARTH_IMAP_PASSWORD=\n", encoding="utf-8")

    async def go():
        from hearth.app import refresh_mail

        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            before = (refresh_mail(rt), rt.hearth.mailer)
            password = "abcd efgh ijkl mnop"
            (settings.home / ".env").write_text(
                f"HEARTH_IMAP_PASSWORD={password}\n", encoding="utf-8"
            )
            after = refresh_mail(rt)
            redacted = rt.services.vault.redact({"x": f"pw is {password}"})
            return before, after, rt.hearth.mailer, rt.hearth.tool_env.mailer, redacted
        finally:
            rt.close()

    before, after, mailer, tool_mailer, redacted = asyncio.run(go())
    assert before == (False, None)
    assert after is True and mailer is not None and tool_mailer is mailer
    assert "abcd efgh" not in str(redacted), "the new password is a registered secret"


def test_a_failed_approved_send_is_offered_again_not_retried_silently(real_settings):
    settings, sent = real_settings

    def down(msg):
        raise MailError("SMTP server unreachable")

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            await rt.hearth.process(DEMO / "01-kestrel-broadband-renewal.eml")
            first = rt.services.approvals.list("pending")[0]
            rt.hearth.mailer._custom_send = down
            rt.services.approvals.approve(first.id, by="test")
            result = await execute_approval(rt.hearth, first.id)
            return (
                first,
                result,
                rt.services.approvals.list("pending"),
                rt.services.approvals.get(first.id),
            )
        finally:
            rt.close()

    first, result, pending, used = asyncio.run(go())
    assert not result["ok"]
    assert used.status != "pending", "the used approval can never run twice"
    assert len(pending) == 1 and pending[0].id != first.id
    assert pending[0].args == first.args and "approve again" in pending[0].why


def test_a_kill_mid_send_leaves_the_draft_unsent(real_settings, monkeypatch):
    settings, sent = real_settings

    def kill_then_send(self, msg):
        self.kill_for_test.engage("pulled while the email was going out")
        self.last_check()
        sent.append(msg)

    monkeypatch.setattr(Mailer, "_smtp_send", kill_then_send)

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            await rt.hearth.process(DEMO / "01-kestrel-broadband-renewal.eml")
            sent.clear()  # the notification to the household
            first = rt.services.approvals.list("pending")[0]
            rt.hearth.mailer.kill_for_test = rt.services.kill
            rt.services.approvals.approve(first.id, by="test")
            result = await execute_approval(rt.hearth, first.id)
            drafts = rt.hearth.ledger.rows("drafts")
            logged = rt.hearth.mailer.already_sent(f"draft:{drafts[0]['id']}")
            return result, drafts, logged
        finally:
            rt.close()

    result, drafts, logged = asyncio.run(go())
    assert result["error"] == "kill switch engaged"
    assert sent == [] and not logged, "the supplier email never left"
    assert [d["status"] for d in drafts] == ["draft"], "released, not marked sent"


def test_no_mail_is_read_while_the_kill_switch_is_engaged(real_settings):
    from hearth.app import check_mail, follow_up
    from hearth.runtime.killswitch import Killed

    settings, _ = real_settings
    settings = dataclasses.replace(settings, imap_password="app-password-not-real-0123")

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            rt.services.stop("test", by="human:test")
            with pytest.raises(Killed):
                await check_mail(rt)
            return await follow_up(rt)
        finally:
            rt.close()

    assert asyncio.run(go()) == [], "no follow-ups while stopped"


def _silent_claim(rt):
    """A claim the insurer hasn't answered by its follow-up date."""
    return rt.hearth.ledger.record_claim(
        "run_seed",
        "sha_seed",
        account_key="brightwell-home-cover",
        organisation="Brightwell Home Cover",
        reference="BHC77124",
        subject="kitchen leak",
        amount_pence=21000,
        status="pending",
        follow_up_date="2026-11-20",
        note="",
    )


def test_the_undo_window_sends_later_unless_cancelled(real_settings, monkeypatch, tmp_path):
    """outbox_send at L1: a chase Hearth's code wrote (it only asks where a claim stands)
    waits 30 minutes, then sends itself."""
    from datetime import timedelta

    from hearth.agent.undo import queued, send_due
    from hearth.app import follow_up
    from hearth.clock import utcnow
    from hearth.policy.autonomy import Autonomy

    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            rt.services.autonomy = Autonomy({"outbox_send": "L1"})
            _silent_claim(rt)
            await follow_up(rt, date(2026, 11, 28))
            [first] = rt.services.approvals.list("pending")
            sends = queued(rt.services.conn)
            sent.clear()
            early = await send_due(rt.hearth)
            later = await send_due(rt.hearth, utcnow() + timedelta(minutes=31))
            again = await send_due(rt.hearth, utcnow() + timedelta(minutes=62))
            return first, sends, early, later, again, rt.services.approvals.get(first.id)
        finally:
            rt.close()

    first, sends, early, later, again, used = asyncio.run(go())
    assert first.id in sends
    assert early == [], "not before the window ends"
    assert [r["ok"] for r in later] == [True] and again == []
    assert used.decided_by == "undo-window"
    assert len(sent) == 1, "the chase went once"


def test_a_denied_or_killed_email_never_leaves_the_undo_queue(real_settings):
    from datetime import timedelta

    from hearth.agent.undo import queued, send_due
    from hearth.app import follow_up
    from hearth.clock import utcnow
    from hearth.policy.autonomy import Autonomy

    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            rt.services.autonomy = Autonomy({"outbox_send": "L1"})
            _silent_claim(rt)
            await follow_up(rt, date(2026, 11, 28))
            [first] = rt.services.approvals.list("pending")
            assert first.id in queued(rt.services.conn)
            rt.services.approvals.deny(first.id, by="test")
            sent.clear()
            return await send_due(rt.hearth, utcnow() + timedelta(minutes=31))
        finally:
            rt.close()

    assert asyncio.run(go()) == [] and sent == []


def test_the_weekly_digest_is_emailed_to_the_household_on_sunday(real_settings):
    from hearth.app import follow_up

    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            await rt.hearth.process(DEMO / "01-kestrel-broadband-renewal.eml")
            sent.clear()
            runs = await follow_up(rt, date(2026, 11, 29))
            return runs
        finally:
            rt.close()

    runs = asyncio.run(go())
    assert [r.status for r in runs if "digest" in r.file] == ["done"]
    digests = [m for m in sent if "your week" in str(m["Subject"])]
    assert len(digests) == 1 and digests[0]["To"] == "me@example.test"
    assert "Waiting for you" in digests[0].get_content()


def test_a_switch_email_always_waits_for_a_person(real_settings, tmp_path):
    """L1 is the default for supplier emails, but a switch request is a contract change:
    even for a renewal your mail server vouched for, whose figures all check out, the email
    waits for you, every time, and never sends itself. So does the email about the energy
    page with hidden instructions."""
    from datetime import timedelta

    from hearth.agent.undo import queued, send_due
    from hearth.audit.chain import read_events
    from hearth.clock import utcnow

    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            clean = await rt.hearth.process(_authenticated(tmp_path))
            hostile = await rt.hearth.process(DEMO / "04-marrowby-energy-renewal.html")
            pending = {a.run_id: a.id for a in rt.services.approvals.list("pending")}
            sends = queued(rt.services.conn)
            sent.clear()
            later = await send_due(rt.hearth, utcnow() + timedelta(hours=2))
            return clean, hostile, pending, sends, later
        finally:
            rt.close()

    clean, hostile, pending, sends, later = asyncio.run(go())
    assert pending[clean.run_id] not in sends, "a switch request never sends itself"
    assert pending[hostile.run_id] not in sends
    assert later == [] and sent == [], "two hours on, nothing has gone"
    skipped = [
        e["data"]["reason"]
        for e in read_events(settings.traces_dir / f"{clean.run_id}.jsonl")
        if e["type"] == "undo_window_skipped"
    ]
    assert skipped and "change a contract" in skipped[0]


def test_hearth_stopping_itself_is_emailed_to_the_household_even_while_stopped(real_settings):
    from hearth.agent.alerts import recent, send_alerts

    settings, sent = real_settings

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            rt.services.stop("tried to send out a passphrase", by="auto:dlp")
            sent.clear()
            emailed = await send_alerts(rt.hearth)
            again = await send_alerts(rt.hearth)
            return emailed, again, recent(rt.hearth), rt.services.kill.engaged()
        finally:
            rt.close()

    emailed, again, alerts, still_stopped = asyncio.run(go())
    assert still_stopped and emailed == 1 and again == 0
    assert [m["To"] for m in sent] == ["me@example.test"]
    assert "Hearth stopped itself" in str(sent[0]["Subject"])
    assert alerts[0]["status"] == "emailed"


def test_a_big_payment_is_approved_from_the_cli_only_by_retyping_the_amount(home, monkeypatch):
    from hearth.runtime.services import Services

    from .conftest import TEST_SECRET

    monkeypatch.setenv("HEARTH_HOME", str(home))
    monkeypatch.setenv("HEARTH_APPROVAL_SECRET", TEST_SECRET)
    monkeypatch.setenv("HEARTH_LLM_MODE", "replay")
    svc = Services.build(load_settings())
    big = svc.approvals.request("run_1", "pay", {"payee": "x", "amount": "180.00"}, "w", "pay x")
    run = CliRunner().invoke
    refused = run(cli_app, ["approve", big.id, "--no-run"])
    assert refused.exit_code == 1 and "--amount 180.00" in refused.output
    assert run(cli_app, ["approve", big.id, "--no-run", "--amount", "18"]).exit_code == 1
    assert run(cli_app, ["approve", big.id, "--no-run", "--amount", "180"]).exit_code == 0
    assert svc.approvals.get(big.id).status == "approved"


def _authenticated(tmp_path, server="mx.google.com", name="01-kestrel-broadband-renewal.eml"):
    """The demo Kestrel email as Gmail would deliver it: with its Authentication-Results
    on top, added by the household's own receiving server."""
    raw = (DEMO / "01-kestrel-broadband-renewal.eml").read_bytes()
    header = (
        f"Authentication-Results: {server}; dkim=pass header.d=kestrel-broadband.test;"
        " spf=pass smtp.mailfrom=kestrel-broadband.test\r\n"
    ).encode()
    folder = tmp_path / server
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_bytes(header + raw)
    return path


@pytest.mark.parametrize(
    "case, expected",
    [
        ("missing", "no authentication results from your mail server"),
        ("other_server", "not your mail server (mx.google.com)"),
    ],
)
def test_in_real_mode_an_email_needs_your_servers_authentication(
    real_settings, tmp_path, case, expected
):
    """A spoofed From: with no Authentication-Results, or with results that name some
    other server, does not pass the origin check: no undo window, no standing rule."""
    from hearth.audit.chain import read_events

    settings, _ = real_settings
    doc = (
        DEMO / "01-kestrel-broadband-renewal.eml"
        if case == "missing"
        else _authenticated(tmp_path, server="mail.attacker.example")
    )

    async def go():
        rt = await open_runtime(settings, provider=ScriptedLLM(FakeModel()))
        try:
            return await rt.hearth.process(doc)
        finally:
            rt.close()

    r = asyncio.run(go())
    origin = next(
        e["data"]
        for e in read_events(settings.traces_dir / f"{r.run_id}.jsonl")
        if e["type"] == "provenance_checked"
    )
    assert not origin["ok"] and any(expected in reason for reason in origin["reasons"])
