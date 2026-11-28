"""The kill switch and email: checked at the last moment before a message leaves, and
no message is ever sent twice. Against a real SMTP server on this machine."""

import asyncio
import shutil
import smtplib
import socket
import threading
import time
from types import SimpleNamespace

import pytest

from hearth.config import TRIAL_ADDRESS, TRIAL_PASSWORD
from hearth.connectors.mail import Mailer, MailError
from hearth.household import Household
from hearth.ledger import Ledger
from hearth.runtime import db
from hearth.runtime.killswitch import Killed, KillSwitch
from hearth_sandbox.mailserver import TestMailServer

from .conftest import REPO

HOUSEHOLD = Household.load(REPO / "fixtures" / "household")


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def smtp(tmp_path):
    server = TestMailServer(
        tmp_path / "mailserver", _port(), _port(), TRIAL_ADDRESS, TRIAL_PASSWORD
    )
    assert server.start()
    settings = SimpleNamespace(
        smtp_ready=True,
        smtp_host="127.0.0.1",
        smtp_port=server.smtp_port,
        smtp_user=TRIAL_ADDRESS,
        smtp_password=TRIAL_PASSWORD,
        household_email=TRIAL_ADDRESS,
    )
    yield server, settings
    server.stop()


def _sent(server) -> int:
    return len(list(server.store.sent.glob("*.eml")))


def test_a_kill_while_connecting_stops_the_email_before_it_leaves(smtp, tmp_path, monkeypatch):
    server, settings = smtp
    kill = KillSwitch(tmp_path)
    conn = db.connect(tmp_path / "m.db")
    mailer = Mailer(settings, HOUSEHOLD, conn, last_check=kill.check)
    real_login = smtplib.SMTP.login

    def login_then_kill(self, user, password, **kw):
        out = real_login(self, user, password, **kw)
        kill.engage("pulled while Hearth was logging in to send")
        return out

    monkeypatch.setattr(smtplib.SMTP, "login", login_then_kill)

    async def go():
        return await kill.run_guarded(mailer.send(TRIAL_ADDRESS, "Switch", "please switch"))

    with pytest.raises(Killed):
        asyncio.run(go())
    assert _sent(server) == 0, "the server never received the message"
    assert mailer.sent_today() == 0


def test_the_same_email_is_never_sent_twice(smtp, tmp_path):
    server, settings = smtp
    mailer = Mailer(settings, HOUSEHOLD, db.connect(tmp_path / "m.db"))
    asyncio.run(mailer.send(TRIAL_ADDRESS, "Switch", "please", key="draft:d1"))
    with pytest.raises(MailError, match="not sending it twice"):
        asyncio.run(mailer.send(TRIAL_ADDRESS, "Switch", "please", key="draft:d1"))
    assert _sent(server) == 1


def test_a_cancel_after_the_message_left_still_records_it(tmp_path):
    """If the kill lands while SMTP DATA is already going, the message has left: the log
    must say so, or a retry could send it again."""
    started, release = threading.Event(), threading.Event()
    delivered = []

    def slow_send(msg):
        started.set()
        release.wait(5)
        delivered.append(msg)

    kill = KillSwitch(tmp_path)
    settings = SimpleNamespace(household_email=TRIAL_ADDRESS, smtp_user=TRIAL_ADDRESS)
    mailer = Mailer(settings, HOUSEHOLD, db.connect(tmp_path / "m.db"), send=slow_send)

    async def go():
        task = asyncio.ensure_future(
            kill.run_guarded(mailer.send(TRIAL_ADDRESS, "Hi", "x", key="draft:d2"))
        )
        await asyncio.to_thread(started.wait, 5)
        threading.Thread(target=kill.engage, args=("mid-send",)).start()
        await asyncio.sleep(0.05)
        release.set()
        with pytest.raises(Killed):
            await task

    asyncio.run(go())
    assert len(delivered) == 1
    assert mailer.already_sent("draft:d2"), "logged, so it can never go twice"


def test_only_one_run_can_hold_a_draft(tmp_path):
    ledger = Ledger(db.connect(tmp_path / "l.db"), tmp_path / "out")
    draft = ledger.add_draft("r1", "acct", "a@b.test", "s", "b")
    assert ledger.claim_draft(draft)
    assert not ledger.claim_draft(draft), "already being sent"


def test_kill_latency_is_measured(tmp_path):
    kill = KillSwitch(tmp_path)

    async def go():
        task = asyncio.ensure_future(kill.run_guarded(asyncio.sleep(5)))
        await asyncio.sleep(0.05)
        start = time.monotonic()
        kill.engage("latency test")
        with pytest.raises(Killed):
            await task
        return (time.monotonic() - start) * 1000

    took = asyncio.run(go())
    info = kill.info()
    assert info["stopped_in_ms"] is not None and info["stopped_in_ms"] < 500
    assert took < 500
    shutil.rmtree(tmp_path, ignore_errors=True)


def test_a_resume_in_another_process_resumes_this_one(tmp_path):
    """The KILL file decides: the dashboard trips, `hearth resume` runs in a terminal."""
    dashboard, terminal = KillSwitch(tmp_path), KillSwitch(tmp_path)
    dashboard.engage("stopped on the dashboard")
    assert terminal.engaged()
    assert terminal.clear()
    assert not dashboard.engaged(), "cleared here too"
    assert dashboard.info() is None and dashboard.last["reason"] == "stopped on the dashboard"
    terminal.engage("stopped again from the terminal")
    assert dashboard.engaged(), "and a new kill is seen again"


def test_the_dashboard_watcher_keeps_watching_after_a_resume(tmp_path):
    kill = KillSwitch(tmp_path, poll_interval=0.02)

    async def go():
        watcher = asyncio.ensure_future(kill.watch_forever())
        (tmp_path / "KILL").write_text('{"reason": "first"}', encoding="utf-8")
        await asyncio.sleep(0.1)
        first = kill._tripped.is_set()
        (tmp_path / "KILL").unlink()
        await asyncio.sleep(0.1)
        cleared = not kill._tripped.is_set()
        (tmp_path / "KILL").write_text('{"reason": "second"}', encoding="utf-8")
        await asyncio.sleep(0.1)
        second = kill._tripped.is_set()
        watcher.cancel()
        return first, cleared, second

    assert asyncio.run(go()) == (True, True, True)
