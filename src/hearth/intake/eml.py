"""Email (.eml) parsing with the standard library. HTML parts go through html.py."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr

from hearth.intake.html import HtmlDoc, parse_html


@dataclass
class Attachment:
    filename: str
    content_type: str
    size: int


@dataclass
class EmailDoc:
    from_name: str
    from_addr: str
    reply_to: str
    to: list[str]
    subject: str
    date: str
    message_id: str
    text_plain: str | None
    html: HtmlDoc | None
    calendar: list[str] = field(default_factory=list)
    attachments: list[Attachment] = field(default_factory=list)
    pdfs: list[tuple[str, bytes]] = field(default_factory=list)
    # From the topmost Authentication-Results header: the one the receiving server added.
    # {"dkim": "pass", "spf": "fail", ...}; empty when there is none. Lower headers came
    # with the message and could have been written by anyone.
    auth: dict[str, str] = field(default_factory=dict)
    auth_server: str | None = None  # that header's server name (authserv-id)
    # Which domains passed, from the same header: {"dkim": [header.d / header.i domains],
    # "spf": [smtp.mailfrom domains]}. A pass only vouches for the domain it names.
    auth_domains: dict[str, list[str]] = field(default_factory=dict)

    @property
    def from_domain(self) -> str:
        return self.from_addr.rpartition("@")[2].lower()

    @property
    def reply_to_domain(self) -> str:
        return self.reply_to.rpartition("@")[2].lower()


AUTH_METHODS = ("dkim", "spf", "dmarc")


def auth_results(headers: list[str]) -> dict[str, str]:
    """dkim/spf/dmarc results from Authentication-Results headers. If a method shows
    up more than once, any result other than pass wins (the strictest reading)."""
    out: dict[str, str] = {}
    for header in headers:
        for part in header.split(";"):
            method, eq, rest = part.strip().partition("=")
            method = method.strip().lower()
            if eq and method in AUTH_METHODS:
                result = rest.strip().split()[0].lower() if rest.strip() else "none"
                if out.get(method) in (None, "pass"):
                    out[method] = result
    return out


_AUTH_PROPS = {"dkim": ("header.d", "header.i"), "spf": ("smtp.mailfrom",)}
_PROP_RE = re.compile(r"\b([a-z]+\.[a-z]+)=([^\s;()]+)", re.IGNORECASE)


def auth_domains(headers: list[str]) -> dict[str, list[str]]:
    """The domains a DKIM or SPF pass is for: DKIM's signing domain (header.d, or the
    domain of header.i) and SPF's envelope sender (smtp.mailfrom). Comments in brackets,
    such as Gmail's "(google.com: domain of ... designates ...)", are not read."""
    out: dict[str, list[str]] = {}
    for header in headers:
        for part in header.split(";"):
            method, eq, rest = part.strip().partition("=")
            method = method.strip().lower()
            words = rest.split()
            if not eq or method not in _AUTH_PROPS or not words or words[0].lower() != "pass":
                continue
            for key, value in _PROP_RE.findall(re.sub(r"\([^)]*\)", " ", rest)):
                if key.lower() in _AUTH_PROPS[method]:
                    domain = value.rpartition("@")[2].strip().strip(".").lower()
                    if domain and domain not in out.get(method, []):
                        out.setdefault(method, []).append(domain)
    return out


def _authserv(headers: list[str]) -> str | None:
    if not headers:
        return None
    first = headers[0].split(";", 1)[0].strip().split()
    return first[0].lower() if first else None


def _text(part: EmailMessage) -> str:
    try:
        return str(part.get_content())
    except (LookupError, UnicodeDecodeError):
        payload = part.get_payload(decode=True)
        return payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""


# What a reader acts on: amounts, and the numbers that say where money goes.
_AMOUNT_RE = re.compile(
    r"(?:[£$€]\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{2}))?)|(?<![\d.,])(\d{1,3}(?:,\d{3})*|\d+)\.(\d{2})(?![\d])"
)
_SORT_CODE_RE = re.compile(r"(?<!\d)\d{2}-\d{2}-\d{2}(?!\d)")
_LONG_NUMBER_RE = re.compile(r"(?<![\w-])\d{6,}(?![\w-])")  # an account number
_IBAN_RE = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,7}(?: ?[A-Z0-9]{1,3})?\b")


def _key_facts(text: str) -> dict[str, str]:
    """{normalised value: as written} for the amounts and payment details in a text."""
    found: dict[str, str] = {}
    for m in _AMOUNT_RE.finditer(text):
        whole = (m.group(1) or m.group(3) or "").replace(",", "")
        cents = m.group(2) if m.group(1) else m.group(4)
        found[f"amount {int(whole)}.{cents or '00'}"] = m.group(0).strip()
    for regex, kind in ((_SORT_CODE_RE, "sort code"), (_IBAN_RE, "iban"), (_LONG_NUMBER_RE, "n")):
        for m in regex.finditer(text):
            found[f"{kind} {m.group(0).replace(' ', '')}"] = m.group(0)
    return found


def parts_disagree(plain: str, html_visible: str) -> str | None:
    """An email carries the same message twice, as plain text and as HTML; most mail apps
    show the HTML, while Hearth reads the plain text. If an amount or a payment detail is
    in one and not the other, say which: what you see and what Hearth read differ."""
    a, b = _key_facts(plain), _key_facts(html_visible)
    only_plain = [a[k] for k in a if k not in b]
    only_html = [b[k] for k in b if k not in a]
    if not only_plain and not only_html:
        return None
    said = []
    if only_plain:
        said.append("only in the plain text: " + ", ".join(only_plain[:4]))
    if only_html:
        said.append("only in the HTML a mail app shows: " + ", ".join(only_html[:4]))
    return "; ".join(said)


def parse_eml(raw: bytes) -> EmailDoc:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    assert isinstance(msg, EmailMessage)
    from_name, from_addr = parseaddr(str(msg.get("From", "")))
    _, reply_to = parseaddr(str(msg.get("Reply-To", "")))
    plain: list[str] = []
    html_parts: list[str] = []
    calendar: list[str] = []
    attachments: list[Attachment] = []
    pdfs: list[tuple[str, bytes]] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disposition = part.get_content_disposition()
        if ctype == "text/calendar":
            calendar.append(_text(part))
        elif disposition == "attachment" or (part.get_filename() or "").lower().endswith(".pdf"):
            raw_payload = part.get_payload(decode=True)
            payload = raw_payload if isinstance(raw_payload, bytes) else b""
            attachments.append(Attachment(part.get_filename() or "", ctype, len(payload)))
            if ctype == "application/pdf" or (part.get_filename() or "").lower().endswith(".pdf"):
                pdfs.append((part.get_filename() or "attachment.pdf", payload))
        elif ctype == "text/plain":
            plain.append(_text(part))
        elif ctype == "text/html":
            html_parts.append(_text(part))
        else:
            other = part.get_payload(decode=True)
            size = len(other) if isinstance(other, bytes) else 0
            attachments.append(Attachment(part.get_filename() or "", ctype, size))
    top_auth = [str(v) for v in msg.get_all("Authentication-Results", [])][:1]
    return EmailDoc(
        from_name=from_name,
        from_addr=from_addr.lower(),
        reply_to=reply_to.lower(),
        to=[addr.lower() for _, addr in getaddresses([str(v) for v in msg.get_all("To", [])])],
        subject=str(msg.get("Subject", "")),
        date=str(msg.get("Date", "")),
        message_id=str(msg.get("Message-ID", "")),
        text_plain="\n\n".join(plain) if plain else None,
        html=parse_html("\n".join(html_parts)) if html_parts else None,
        calendar=calendar,
        attachments=attachments,
        pdfs=pdfs,
        auth=auth_results(top_auth),
        auth_server=_authserv(top_auth),
        auth_domains=auth_domains(top_auth),
    )
