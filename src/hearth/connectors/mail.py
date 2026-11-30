"""Real-life mail: read your mailbox (read-only) and send email (to you, or to your
suppliers after you approve).

Reading (IMAP):
- The folder is opened read-only and messages are fetched with BODY.PEEK, so nothing
  is marked read, moved or deleted.
- Only headers are read first. A message body is downloaded only when the mail is from
  one of the household's registered supplier domains, or its subject looks like a bill,
  renewal or statement. Everything else stays private: it is never sent to a model.

Sending (SMTP):
- Recipients are limited, in code, to the household's own address and the contacts in
  the household profile. Anything else is refused.
- A daily cap (config/limits.toml [mail] max_per_day) bounds how much Hearth can send.
- Who may trigger a send is decided by the policy engine: messages to the household
  itself are allowed; messages to anyone else need a human approval.
"""

from __future__ import annotations

import asyncio
import contextlib
import email
import imaplib
import json
import re
import smtplib
import sqlite3
import ssl
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import make_msgid, parseaddr
from pathlib import Path
from typing import Any

from hearth.clock import iso, utcnow
from hearth.household import Household

BILL_WORDS = re.compile(
    r"\b(bill|billing|invoice|e-?statement|statement|renewal|renew(?:s|ing)?|payment due|"
    r"due date|amount due|premium|policy|tariff|contract|price change|direct debit|autopay|"
    r"auto-?debit|recharge|subscription)\b",
    re.IGNORECASE,
)
MAX_PER_FETCH = 40
FIRST_RUN_DAYS = 14

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_log (
    id TEXT PRIMARY KEY, at TEXT NOT NULL, run_id TEXT, to_addr TEXT NOT NULL, subject TEXT,
    send_key TEXT
);
"""


class MailError(RuntimeError):
    pass


def is_local(host: str) -> bool:
    """The trial mode test server: plain connections on this machine only."""
    return host in ("127.0.0.1", "localhost", "::1")


def tls_context() -> ssl.SSLContext:
    """OS trust store when available (works behind antivirus HTTPS scanning)."""
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        return ssl.create_default_context()


def _twice(open_conn: Callable[[], Any]) -> Any:
    """Open a connection, and try once more if the first attempt times out or is reset:
    some networks drop a first connection (seen with Gmail's SMTP, 30 Nov 2026). Safe to
    repeat: nothing has been read or sent at this point."""
    try:
        return open_conn()
    except (TimeoutError, ConnectionError, smtplib.SMTPConnectError):
        return open_conn()


def imap_connect(settings: Any) -> imaplib.IMAP4:
    host, port = settings.imap_host, getattr(settings, "imap_port", 993)
    if is_local(host):
        return _twice(lambda: imaplib.IMAP4(host, port, timeout=30))
    return _twice(lambda: imaplib.IMAP4_SSL(host, port, ssl_context=tls_context(), timeout=30))


def smtp_connect(settings: Any) -> smtplib.SMTP:
    host, port = settings.smtp_host, settings.smtp_port
    if is_local(host):
        return _twice(lambda: smtplib.SMTP(host, port, timeout=30))
    if port == 465:
        return _twice(lambda: smtplib.SMTP_SSL(host, port, context=tls_context(), timeout=30))
    server = _twice(lambda: smtplib.SMTP(host, port, timeout=30))
    server.starttls(context=tls_context())
    return server


def _said(exc: Exception) -> str:
    raw = getattr(exc, "smtp_error", None)
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(exc)
    return " ".join(text.split())[:100]


def sign_in_problem(settings: Any, kind: str) -> str | None:
    """Sign in to the mailbox (kind "imap") or the sending server ("smtp") and straight
    back out, reading and sending nothing. None if the provider accepted the user and
    password, else what went wrong. For `hearth doctor`: without it, a password the
    provider refuses would only show up at the first mail check."""
    if kind == "imap":
        user, password = settings.imap_user, settings.imap_password
        where = f"{settings.imap_host}:{getattr(settings, 'imap_port', 993)}"
    else:
        user, password = settings.smtp_user, settings.smtp_password
        where = f"{settings.smtp_host}:{settings.smtp_port}"
    try:
        if kind == "imap":
            conn = imap_connect(settings)
            try:
                conn.login(user, password)
            finally:
                with contextlib.suppress(Exception):
                    conn.logout()
        else:
            server = smtp_connect(settings)
            try:
                server.login(user, password)
            finally:
                with contextlib.suppress(Exception):
                    server.quit()
    except imaplib.IMAP4.abort as exc:
        return f"could not reach {where} ({_said(exc)})"
    except (imaplib.IMAP4.error, smtplib.SMTPAuthenticationError) as exc:
        return f"sign-in refused ({_said(exc)}): check the app password, see REAL_LIFE.md"
    except OSError as exc:  # timeouts, TLS, DNS; smtplib's errors are OSErrors too
        return f"could not reach {where} ({type(exc).__name__}: {_said(exc)})"
    return None


# --- reading ---------------------------------------------------------------------------


@dataclass
class FetchReport:
    checked: int = 0
    saved: list[Path] = field(default_factory=list)
    skipped: int = 0
    last_uid: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


FORWARDED = re.compile(r"^\s*(fwd?|fw)\s*:", re.IGNORECASE)


def is_relevant(
    from_header: str, subject: str, household: Household, own: str | None = None
) -> str | None:
    """Why this mail looks like household admin, or None if it does not.

    Mail the household forwards from its own address ("Fwd: ...") is always read: that
    is how to hand Hearth one email without it reading anything else. (A forward is
    never acted on by a standing rule: its sender is the household, not the supplier.)"""
    _, addr = parseaddr(from_header or "")
    if own and addr.lower() == own.strip().lower() and FORWARDED.match(subject or ""):
        return "forwarded by you"
    domain = addr.rpartition("@")[2].lower()
    if domain and any(domain == d or domain.endswith("." + d) for d in household.contact_domains()):
        return "from a registered supplier"
    if BILL_WORDS.search(subject or ""):
        return "subject looks like a bill or renewal"
    return None


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-")[:40] or "mail"


class Mailbox:
    def __init__(
        self,
        settings: Any,
        household: Household,
        state_path: Path,
        connect: Callable[[], Any] | None = None,
    ):
        self.settings = settings
        self.household = household
        self.state_path = Path(state_path)
        self._connect = connect or self._default_connect

    def _default_connect(self) -> imaplib.IMAP4:
        return imap_connect(self.settings)

    def _state(self) -> dict[str, Any]:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {}

    def fetch(self, inbox_dir: Path) -> FetchReport:
        if not self.settings.mail_ready:
            raise MailError("mailbox not configured: set HEARTH_IMAP_USER and HEARTH_IMAP_PASSWORD")
        state = self._state()
        last = int(state.get("last_uid", 0))
        report = FetchReport(last_uid=last)
        conn = self._connect()
        try:
            conn.login(self.settings.imap_user, self.settings.imap_password)
            typ, _ = conn.select(self.settings.imap_folder, readonly=True)
            if typ != "OK":
                raise MailError(f"cannot open folder {self.settings.imap_folder}")
            if last:
                typ, data = conn.uid("search", None, f"UID {last + 1}:*")  # type: ignore[arg-type]
            else:
                since = (date.today() - timedelta(days=FIRST_RUN_DAYS)).strftime("%d-%b-%Y")
                typ, data = conn.uid("search", None, f"SINCE {since}")  # type: ignore[arg-type]
            uids = sorted(int(u) for u in (data[0] or b"").split() if int(u) > last)
            for uid in uids[-MAX_PER_FETCH:]:
                report.checked += 1
                report.last_uid = max(report.last_uid, uid)
                typ, head = conn.uid("fetch", str(uid), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
                raw_head = next((part[1] for part in head if isinstance(part, tuple)), b"")
                headers = email.message_from_bytes(raw_head, policy=default_policy)
                why = is_relevant(
                    str(headers.get("From", "")),
                    str(headers.get("Subject", "")),
                    self.household,
                    own=getattr(self.settings, "household_email", None),
                )
                if why is None:
                    report.skipped += 1
                    continue
                typ, body = conn.uid("fetch", str(uid), "(BODY.PEEK[])")
                raw = next((part[1] for part in body if isinstance(part, tuple)), b"")
                if not raw:
                    continue
                inbox_dir.mkdir(parents=True, exist_ok=True)
                dest = inbox_dir / f"mail-{uid}-{_slug(str(headers.get('Subject', '')))}.eml"
                dest.write_bytes(raw)
                report.saved.append(dest)
                report.reasons[why] = report.reasons.get(why, 0) + 1
        finally:
            try:
                conn.logout()
            except Exception:
                pass
        state.update({"last_uid": report.last_uid, "checked_at": iso(utcnow())})
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        return report


# --- sending ---------------------------------------------------------------------------


class Mailer:
    def __init__(
        self,
        settings: Any,
        household: Household,
        conn: sqlite3.Connection,
        max_per_day: int = 10,
        send: Callable[[EmailMessage], None] | None = None,
        last_check: Callable[[], None] | None = None,
    ):
        self.settings = settings
        self.household = household
        self.conn = conn
        self.max_per_day = max_per_day
        self._custom_send = send
        # Called at the last moment before the message leaves (the kill switch check):
        # after connecting and logging in, right before the SMTP DATA.
        self.last_check = last_check or (lambda: None)
        conn.executescript(SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(mail_log)")}
        if "send_key" not in cols:  # a mail log from before send keys
            conn.execute("ALTER TABLE mail_log ADD COLUMN send_key TEXT")

    @property
    def household_address(self) -> str | None:
        return self.settings.household_email

    def allowed(self) -> set[str]:
        out = {c.lower() for c in self.household.contacts().values()}
        if self.household_address:
            out.add(self.household_address.lower())
        return out

    def sent_today(self) -> int:
        day = utcnow().date().isoformat()
        row = self.conn.execute(
            "SELECT COUNT(*) FROM mail_log WHERE substr(at, 1, 10) = ?", (day,)
        ).fetchone()
        return int(row[0])

    def _smtp_send(self, msg: EmailMessage) -> None:
        s = self.settings
        if not s.smtp_ready:
            raise MailError(
                "sending not configured: set HEARTH_SMTP_USER, HEARTH_SMTP_PASSWORD"
                " and HEARTH_HOUSEHOLD_EMAIL"
            )
        server = smtp_connect(s)
        try:
            server.login(s.smtp_user, s.smtp_password)
            self.last_check()  # past this line the message is on its way: no undo
            server.send_message(msg)
        finally:
            server.quit()

    def _deliver(self, msg: EmailMessage) -> None:
        if self._custom_send is None:
            self._smtp_send(msg)
        else:
            self.last_check()
            self._custom_send(msg)

    def already_sent(self, key: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM mail_log WHERE send_key = ?", (key,)).fetchone()
        return row is not None

    async def send(
        self,
        to: str,
        subject: str,
        body: str,
        run_id: str | None = None,
        attachments: list[tuple[str, bytes, str]] | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        """Send one email. `key` makes it idempotent: a message with the same key is
        never sent twice, whatever retries or approvals happen later."""
        to = to.strip().lower()
        if key and self.already_sent(key):
            raise MailError(f"already sent ({key}); not sending it twice")
        if to not in self.allowed():
            raise MailError(f"{to} is not the household or one of its registered contacts")
        if self.sent_today() >= self.max_per_day:
            raise MailError(f"daily email limit of {self.max_per_day} reached")
        msg = EmailMessage()
        msg["From"] = self.settings.smtp_user or self.household_address or "hearth@localhost"
        msg["To"] = to
        msg["Subject"] = subject
        msg["Message-ID"] = make_msgid(domain="hearth.local")
        msg["X-Hearth-Run"] = run_id or ""
        if to == (self.household_address or "").lower():
            msg.set_content(body + "\n\n-- \nSent by Hearth, your household admin agent.\n")
        else:
            from hearth.disclosure import SUPPLIER_DISCLOSURE

            if SUPPLIER_DISCLOSURE not in body:  # drafts get it when made (ledger.add_draft)
                raise MailError("a supplier email must say it was written by Hearth, an AI agent")
            msg.set_content(body + "\n")
        for name, data, mime in attachments or []:
            maintype, _, subtype = mime.partition("/")
            msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
        # The send runs in a thread, which a cancel cannot stop once SMTP DATA has
        # started. So a cancel (the kill switch) waits for the thread to finish and
        # still records what it did: the log never misses a message that left.
        delivery = asyncio.ensure_future(asyncio.to_thread(self._deliver, msg))
        cancelled = False
        while not delivery.done():
            try:
                await asyncio.wait({delivery})  # a cancel here leaves the thread running
            except asyncio.CancelledError:
                cancelled = True
        try:
            delivery.result()
        except BaseException:  # stopped by the last check, or failed: nothing left
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        self._log(msg, run_id, to, subject, key)
        if cancelled:
            raise asyncio.CancelledError
        return {"message_id": str(msg["Message-ID"]), "to": to, "subject": subject}

    def _log(
        self, msg: EmailMessage, run_id: str | None, to: str, subject: str, key: str | None
    ) -> None:
        self.conn.execute(
            "INSERT INTO mail_log (id, at, run_id, to_addr, subject, send_key)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (str(msg["Message-ID"]), iso(utcnow()), run_id, to, subject, key),
        )
