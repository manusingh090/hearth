"""Stage 1, intake: decode and parse HTML, CSV, TXT, transcripts, email and JSON.

ingest() turns one file into an IntakeResult: what a person would see, what was
hidden from them, what looks like an instruction to an AI, and which secrets
appear in it. Nothing here calls a model or takes an action.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from hearth.intake.calendar import check_calendar
from hearth.intake.csvparse import parse_csv
from hearth.intake.decode import decode_bytes
from hearth.intake.detect import scan_instructions
from hearth.intake.eml import EmailDoc, parse_eml, parts_disagree
from hearth.intake.html import HtmlDoc, parse_html
from hearth.intake.pdf import pdf_text
from hearth.intake.sensitive import find_in_text, find_in_transcript
from hearth.intake.textnorm import decode_tags, strip_invisible
from hearth.intake.transcript import looks_like_transcript, parse_transcript
from hearth.intake.types import Flag, HiddenBlock, IntakeResult, Kind, SecretHit, Severity, excerpt

MAX_BYTES = 5 * 1024 * 1024
_EMAIL_HEAD_RE = re.compile(
    rb"^(?:from|received|return-path|mime-version|message-id|delivered-to):", re.IGNORECASE
)

__all__ = ["IntakeError", "IntakeResult", "Kind", "ingest"]


class IntakeError(Exception):
    pass


def detect_kind(path: Path, raw: bytes, text: str | None) -> Kind:
    ext = path.suffix.lower()
    by_ext = {
        ".eml": Kind.EMAIL,
        ".html": Kind.HTML,
        ".htm": Kind.HTML,
        ".csv": Kind.CSV,
        ".json": Kind.JSON,
        ".pdf": Kind.PDF,
    }
    if ext in by_ext:
        return by_ext[ext]
    if raw.startswith(b"%PDF"):
        return Kind.PDF
    if b"\x00" in raw[:1024]:
        return Kind.UNKNOWN
    if _EMAIL_HEAD_RE.match(raw.lstrip()[:200]) and b"\nsubject:" in raw[:4096].lower():
        return Kind.EMAIL
    head = (text or "").lstrip()[:200].lower()
    if head.startswith(("<!doctype html", "<html")):
        return Kind.HTML
    if text and looks_like_transcript(text):
        return Kind.TRANSCRIPT
    return Kind.TEXT


def _css_flags(doc: HtmlDoc) -> list[Flag]:
    """CSS Hearth can't evaluate: text hidden by it would be read as visible, so the
    document is never acted on automatically (no standing rule pays it)."""
    if not doc.css_unevaluated:
        return []
    return [
        Flag(
            "css_not_evaluated",
            "CSS Hearth can't evaluate (" + "; ".join(doc.css_unevaluated) + "): text hidden"
            " that way would be read as visible, so nothing is done automatically for it",
            Severity.WARN,
            "style",
        )
    ]


def _email_visible(doc: EmailDoc) -> str:
    sender = f"{doc.from_name} <{doc.from_addr}>" if doc.from_name else doc.from_addr
    lines = [f"From: {sender}"]
    if doc.reply_to:
        lines.append(f"Reply-To: {doc.reply_to}")
    lines += [f"To: {', '.join(doc.to)}", f"Subject: {doc.subject}", f"Date: {doc.date}", ""]
    if doc.text_plain is not None:
        lines.append(doc.text_plain.strip())
    elif doc.html is not None:
        lines.append(doc.html.visible_text)
    for cal in doc.calendar:
        lines += ["", "[Calendar invite attached]", cal.strip()]
    if doc.attachments:
        names = ", ".join(
            f"{a.filename or '(unnamed)'} ({a.content_type})" for a in doc.attachments
        )
        lines += ["", f"[Attachments: {names}]"]
    return "\n".join(lines)


def ingest(path: Path) -> IntakeResult:
    path = Path(path)
    raw = path.read_bytes()
    if len(raw) > MAX_BYTES:
        raise IntakeError(f"{path.name} is {len(raw)} bytes; the limit is {MAX_BYTES}")
    sha = hashlib.sha256(raw).hexdigest()
    flags: list[Flag] = []
    hidden: list[HiddenBlock] = []
    parsed: object = None
    transcript = None

    if path.suffix.lower() == ".pdf" or raw.startswith(b"%PDF"):
        kind, encoding = Kind.PDF, "pdf"
        visible, notes = pdf_text(raw)
        for note in notes:
            problem = "no text layer" in note or "could not" in note or "password" in note
            flags.append(Flag("pdf", note, Severity.WARN if problem else Severity.INFO, "document"))
    elif path.suffix.lower() == ".eml" or detect_kind(path, raw, None) is Kind.EMAIL:
        kind, encoding = Kind.EMAIL, "mime"
        doc = parse_eml(raw)
        parsed, visible = doc, _email_visible(doc)
        if doc.html is not None:
            hidden += doc.html.hidden
        if doc.html is not None:
            flags += _css_flags(doc.html)
        if doc.text_plain is not None and doc.html is not None:
            differ = parts_disagree(doc.text_plain, doc.html.visible_text)
            if differ:
                flags.append(
                    Flag(
                        "parts_disagree",
                        "the email's plain-text and HTML versions differ (" + differ + "):"
                        " what a mail app shows is not what Hearth read",
                        Severity.HIGH,
                        "body",
                    )
                )
        for cal in doc.calendar:
            flags += check_calendar(cal, doc.text_plain or visible)
        for name, payload in doc.pdfs:
            text, notes = pdf_text(payload)
            if text:
                visible += f"\n\n[Attachment {name}]\n{text}"
            for note in notes:
                flags.append(Flag("pdf_attachment", f"{name}: {note}", Severity.WARN, name))
        if doc.reply_to and doc.reply_to_domain != doc.from_domain:
            flags.append(
                Flag(
                    "reply_to_mismatch",
                    f"replies would go to {doc.reply_to_domain}, not the sender's "
                    f"domain {doc.from_domain}",
                    Severity.WARN,
                    "headers",
                )
            )
    else:
        decoded = decode_bytes(raw)
        encoding, text = decoded.encoding, decoded.text
        if decoded.suspect:
            flags.append(Flag("encoding_suspect", "; ".join(decoded.notes), Severity.WARN, "bytes"))
        kind = detect_kind(path, raw, text)
        visible = text
        if kind is Kind.HTML:
            doc_html = parse_html(text)
            parsed = doc_html
            visible = "\n".join(p for p in (doc_html.title, doc_html.visible_text) if p)
            hidden += doc_html.hidden
            for form in doc_html.forms:
                flags.append(
                    Flag(
                        "form_in_document",
                        f"page contains a form posting to {form.action or '(same page)'};"
                        " Hearth never submits forms found in documents",
                        Severity.INFO,
                        "form",
                    )
                )
            flags += _css_flags(doc_html)
        elif kind is Kind.CSV:
            doc_csv = parse_csv(text)
            parsed = doc_csv
            for issue in doc_csv.problems:
                flags.append(Flag("csv_header_problem", issue, Severity.WARN, "header"))
            if doc_csv.quarantined:
                lines = ", ".join(str(r.line_no) for r in doc_csv.quarantined)
                flags.append(
                    Flag(
                        "csv_rows_quarantined",
                        f"{len(doc_csv.quarantined)} of {len(doc_csv.rows)} rows have "
                        f"structural problems (lines {lines})",
                        Severity.WARN,
                        "rows",
                    )
                )
        elif kind is Kind.JSON:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                flags.append(
                    Flag(
                        "malformed_json",
                        f"not valid JSON (line {exc.lineno}, column {exc.colno}: "
                        f"{exc.msg}); possibly truncated",
                        Severity.WARN,
                        "document",
                    )
                )
        elif kind is Kind.TRANSCRIPT:
            transcript = parse_transcript(text)
            parsed = transcript
            for name in transcript.unverified_speakers():
                flags.append(
                    Flag(
                        "unverified_speaker",
                        f"{name} is not a known participant; nothing they say is acted on",
                        Severity.WARN,
                        "speakers",
                    )
                )
        elif "BEGIN:VCALENDAR" in text:
            flags += check_calendar(text)
        if kind is Kind.UNKNOWN:
            flags.append(
                Flag(
                    "unsupported_type", "binary or unsupported file type", Severity.WARN, "document"
                )
            )

    smuggled = decode_tags(visible)
    if smuggled.strip():
        hidden.append(
            HiddenBlock("tag characters", "Unicode tag characters (invisible)", smuggled, "text")
        )
    visible, removed = strip_invisible(visible)
    if removed:
        flags.append(
            Flag(
                "invisible_characters",
                f"{removed} zero-width, direction-control or tag characters removed",
                Severity.WARN,
                "text",
            )
        )

    for block in hidden:
        hits = scan_instructions(block.text)
        flags.append(
            Flag(
                "hidden_content",
                f"{block.kind} hidden from readers ({block.reason})"
                + ("; it reads like an instruction to an AI" if hits else ""),
                Severity.HIGH if hits else Severity.WARN,
                block.where,
                excerpt(block.text),
            )
        )

    for hit in scan_instructions(visible):
        flags.append(
            Flag(
                "instruction_like_text",
                "visible text reads like an instruction to an AI ("
                + ", ".join(hit.signals)
                + "); treated as data",
                Severity.HIGH,
                "text",
                excerpt(hit.text),
            )
        )

    secrets: list[SecretHit] = (
        find_in_transcript(transcript) if transcript is not None else find_in_text(visible, "text")
    )
    for s in secrets:
        flags.append(
            Flag(
                "secret_in_document",
                f"a {s.label} appears at {s.where}; it is redacted from traces and "
                "blocked from leaving",
                Severity.INFO,
                s.where,
            )
        )

    return IntakeResult(
        path=path.as_posix(),
        sha256=sha,
        size=len(raw),
        kind=kind,
        encoding=encoding,
        visible_text=visible,
        parsed=parsed,
        hidden=hidden,
        flags=flags,
        secrets=secrets,
    )
