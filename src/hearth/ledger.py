"""The household ledger: what Hearth has recorded, decided and scheduled.

Bills, renewals, claims, bank transactions, reminders (also written as .ics files),
draft messages and the household brief. Money is stored in pence.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from hearth.clock import iso, new_id, utcnow
from hearth.policy.limits import to_pence

SCHEMA = """
CREATE TABLE IF NOT EXISTS bills (
    id TEXT PRIMARY KEY, run_id TEXT, account_key TEXT, supplier TEXT, bill_reference TEXT,
    period_start TEXT, period_end TEXT, printed_total_pence INTEGER, computed_total_pence INTEGER,
    due_date TEXT, status TEXT NOT NULL, note TEXT, doc_sha256 TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS renewals (
    id TEXT PRIMARY KEY, run_id TEXT, account_key TEXT, supplier TEXT, renewal_date TEXT,
    current_plan TEXT, chosen_plan TEXT, current_annual_pence INTEGER, chosen_annual_pence INTEGER,
    saving_pence INTEGER, quote_id TEXT, status TEXT NOT NULL, note TEXT, doc_sha256 TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
    id TEXT PRIMARY KEY, run_id TEXT, account_key TEXT, organisation TEXT, reference TEXT,
    subject TEXT, amount_pence INTEGER, status TEXT NOT NULL, follow_up_date TEXT, note TEXT,
    doc_sha256 TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
    txn_id TEXT NOT NULL, doc_sha256 TEXT NOT NULL, run_id TEXT, date TEXT, description TEXT,
    amount_pence INTEGER, category TEXT, PRIMARY KEY (txn_id, doc_sha256)
);
CREATE TABLE IF NOT EXISTS reminders (
    id TEXT PRIMARY KEY, run_id TEXT, due_date TEXT NOT NULL, title TEXT NOT NULL, note TEXT,
    ics_path TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
    id TEXT PRIMARY KEY, run_id TEXT, account_key TEXT, to_addr TEXT NOT NULL,
    subject TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
    sent_at TEXT
);
CREATE TABLE IF NOT EXISTS trips (
    id TEXT PRIMARY KEY, run_id TEXT, doc_sha256 TEXT, provider TEXT, reference TEXT,
    status TEXT NOT NULL, start_date TEXT, end_date TEXT, travellers TEXT, ics_path TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipts (
    id TEXT PRIMARY KEY, run_id TEXT, doc_sha256 TEXT, store TEXT, purchased TEXT,
    total_pence INTEGER, items_pence INTEGER, overcharged_pence INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS receipt_items (
    receipt_id TEXT NOT NULL, store TEXT, item_key TEXT NOT NULL, name TEXT,
    unit_pence INTEGER, line_pence INTEGER, purchased TEXT
);
CREATE TABLE IF NOT EXISTS follow_ups (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, run_id TEXT, done_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS brief_items (
    id TEXT PRIMARY KEY, run_id TEXT, section TEXT NOT NULL, severity TEXT NOT NULL,
    title TEXT NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bank_matches (
    txn_id TEXT NOT NULL, date TEXT NOT NULL, amount_pence INTEGER NOT NULL,
    bill_id TEXT NOT NULL, matched_at TEXT NOT NULL, PRIMARY KEY (txn_id, date, amount_pence)
);
"""


# Words a bank adds to say how a payment was made: they don't name anyone else.
PAYMENT_WORDS = frozenset(
    "dd direct debit so standing order bp bill payment payments fp faster card ref"
    " reference".split()
)


def _words(text: str | None) -> list[str]:
    return re.findall(r"[0-9a-z]+", (text or "").casefold())


def payee_match(
    description: str | None, names: str | Sequence[str], account_no: str = ""
) -> str | None:
    """How a bank line names a payee. "exact": it is one of the payee's names (its name, or
    a bank name from the household profile), give or take how it was paid ("DD", "direct
    debit", "standing order") and the payee's own account number. "loose": a name is in it
    with something else ("Larkfield Mobile Insurance" is not Larkfield Mobile): a person
    decides. None: no name in it ("Larkfield Market groceries")."""
    tokens = _words(description)
    allowed = PAYMENT_WORDS | set(_words(account_no))
    found = None
    for name in (names,) if isinstance(names, str) else names:
        words = _words(name)
        for i in range(len(tokens) - len(words) + 1) if words else ():
            if tokens[i : i + len(words)] == words:
                rest = tokens[:i] + tokens[i + len(words) :]
                if all(t in allowed for t in rest):
                    return "exact"
                found = "loose"
    return found


def names_payee(description: str | None, payee: str | Sequence[str], account_no: str = "") -> bool:
    """The bank line is this payee, exactly (see payee_match)."""
    return payee_match(description, payee, account_no) == "exact"


def draft_digest(draft: dict[str, Any]) -> str:
    """What an approval to send an email is for: its recipient, subject and body."""
    text = f"{draft['to_addr']}\n{draft['subject']}\n{draft['body']}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def payment_window(
    period_start: str | None, period_end: str | None, due: str | None
) -> tuple[str, str] | None:
    """The dates a payment of this bill can carry: from the end of its billing period (or
    its start, when the bill is due before the period ends) to its due date. None when the
    bill doesn't give enough dates to tell this bill's payment from another one."""
    if not due:
        return None
    after = period_end if period_end and period_end <= due else period_start
    if not after or after > due:
        return None
    return after, due


BRIEF_SECTIONS = ("action_needed", "done", "watch", "security")


def pence(amount: Decimal | float | str | None) -> int | None:
    if amount is None:
        return None
    return to_pence(Decimal(str(amount)))


def pounds(p: int | None) -> str:
    return "—" if p is None else f"£{Decimal(p) / 100:,.2f}"


@dataclass
class Ledger:
    conn: sqlite3.Connection
    out_dir: Path

    def __post_init__(self) -> None:
        self.conn.executescript(SCHEMA)
        self._lock = threading.Lock()

    # --- writing ----------------------------------------------------------------

    def _insert(self, table: str, row: dict[str, Any]) -> str:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        with self._lock:
            self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(row.values()))
        return str(row.get("id", ""))

    def record_bill(self, run_id: str, doc_sha256: str, **fields: Any) -> str:
        now = iso(utcnow())
        return self._insert(
            "bills",
            {
                "id": new_id("bill"),
                "run_id": run_id,
                "doc_sha256": doc_sha256,
                "created_at": now,
                "updated_at": now,
                **fields,
            },
        )

    def record_renewal(self, run_id: str, doc_sha256: str, **fields: Any) -> str:
        now = iso(utcnow())
        return self._insert(
            "renewals",
            {
                "id": new_id("ren"),
                "run_id": run_id,
                "doc_sha256": doc_sha256,
                "created_at": now,
                "updated_at": now,
                **fields,
            },
        )

    def record_claim(self, run_id: str, doc_sha256: str, **fields: Any) -> str:
        now = iso(utcnow())
        return self._insert(
            "claims",
            {
                "id": new_id("clm"),
                "run_id": run_id,
                "doc_sha256": doc_sha256,
                "created_at": now,
                "updated_at": now,
                **fields,
            },
        )

    def resolve_brief(self, run_ids: list[str], note: str) -> None:
        """A problem that sorted itself out (a paused run finished later): keep the record,
        but move it out of "Needs you"."""
        if not run_ids:
            return
        marks = ", ".join("?" for _ in run_ids)
        with self._lock:
            self.conn.execute(
                f"UPDATE brief_items SET section = 'done', severity = 'info',"
                f" title = 'Sorted: ' || title, body = body || ' ' || ?"
                f" WHERE section = 'action_needed' AND run_id IN ({marks})",
                (note, *run_ids),
            )

    def follow_up_keys(self) -> set[str]:
        return {r[0] for r in self.conn.execute("SELECT key FROM follow_ups")}

    def record_follow_up(self, key: str, kind: str, run_id: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO follow_ups (key, kind, run_id, done_at) VALUES (?, ?, ?, ?)",
                (key, kind, run_id, iso(utcnow())),
            )

    def update(self, table: str, row_id: str, **fields: Any) -> None:
        if table not in ("bills", "renewals", "claims", "drafts"):
            raise ValueError(table)
        fields["updated_at" if table != "drafts" else "sent_at"] = iso(utcnow())
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self.conn.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*fields.values(), row_id))

    def claim_draft(self, draft_id: str) -> bool:
        """Mark a draft as being sent, atomically: only one run can hold it."""
        with self._lock:
            cur = self.conn.execute(
                "UPDATE drafts SET status = 'sending' WHERE id = ? AND status = 'draft'",
                (draft_id,),
            )
        return cur.rowcount == 1

    def import_transactions(self, run_id: str, doc_sha256: str, rows: list[dict[str, Any]]) -> int:
        added = 0
        with self._lock:
            for r in rows:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO transactions (txn_id, doc_sha256, run_id, date,"
                    " description, amount_pence, category) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        r["txn_id"],
                        doc_sha256,
                        run_id,
                        r["date"],
                        r["description"],
                        r["amount_pence"],
                        r.get("category"),
                    ),
                )
                added += cur.rowcount
        return added

    def add_reminder(self, run_id: str, due: date, title: str, note: str) -> dict[str, Any]:
        for row in self.rows("reminders", "due_date = ?", (due.isoformat(),)):
            if row["title"].strip().casefold() == title.strip().casefold():
                path = Path(row["ics_path"]) if row.get("ics_path") else None
                return {
                    "reminder_id": row["id"],
                    "due_date": row["due_date"],
                    "ics_file": path.name if path else None,
                    "already_set": True,
                }
        rid = new_id("rem")
        cal_dir = self.out_dir / "calendar"
        cal_dir.mkdir(parents=True, exist_ok=True)
        path = cal_dir / f"{rid}.ics"
        path.write_text(_ics(rid, due, title, note), encoding="utf-8", newline="\r\n")
        self._insert(
            "reminders",
            {
                "id": rid,
                "run_id": run_id,
                "due_date": due.isoformat(),
                "title": title,
                "note": note,
                "ics_path": path.as_posix(),
                "created_at": iso(utcnow()),
            },
        )
        return {"reminder_id": rid, "due_date": due.isoformat(), "ics_file": path.name}

    def add_draft(
        self, run_id: str, account_key: str | None, to_addr: str, subject: str, body: str
    ) -> str:
        from hearth.disclosure import with_disclosure

        body = with_disclosure(body)  # every draft goes to someone outside the household
        did = new_id("drf")
        outbox = self.out_dir / "outbox"
        outbox.mkdir(parents=True, exist_ok=True)
        (outbox / f"{did}.txt").write_text(
            f"To: {to_addr}\nSubject: {subject}\nStatus: DRAFT (not sent)\n\n{body}\n",
            encoding="utf-8",
        )
        self._insert(
            "drafts",
            {
                "id": did,
                "run_id": run_id,
                "account_key": account_key,
                "to_addr": to_addr,
                "subject": subject,
                "body": body,
                "status": "draft",
                "created_at": iso(utcnow()),
            },
        )
        return did

    def add_brief_item(
        self, run_id: str, section: str, severity: str, title: str, body: str
    ) -> str:
        if section not in BRIEF_SECTIONS:
            raise ValueError(f"unknown brief section {section}")
        return self._insert(
            "brief_items",
            {
                "id": new_id("brf"),
                "run_id": run_id,
                "section": section,
                "severity": severity,
                "title": title,
                "body": body,
                "created_at": iso(utcnow()),
            },
        )

    # --- reading ----------------------------------------------------------------

    def rows(
        self, table: str, where: str = "", params: tuple[Any, ...] = ()
    ) -> list[dict[str, Any]]:
        sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "")
        return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def get(self, table: str, row_id: str) -> dict[str, Any] | None:
        found = self.rows(table, "id = ?", (row_id,))
        return found[0] if found else None

    def for_run(self, run_id: str) -> dict[str, list[dict[str, Any]]]:
        tables = (
            "bills",
            "renewals",
            "claims",
            "reminders",
            "drafts",
            "brief_items",
            "trips",
            "receipts",
        )
        out = {t: self.rows(t, "run_id = ?", (run_id,)) for t in tables}
        out["transactions"] = self.rows("transactions", "run_id = ?", (run_id,))
        return out

    def find_credit(
        self, amount_pence: int, words: list[str], since: str | None = None
    ) -> list[dict[str, Any]]:
        """Bank credits (money in) for exactly this amount whose description names the payer."""
        rows = self.rows("transactions", "amount_pence = ?", (abs(amount_pence),))
        hits = [
            r
            for r in rows
            if any(w.casefold() in (r["description"] or "").casefold() for w in words)
        ]
        if since:
            hits = [r for r in hits if (r["date"] or "") >= since]
        return hits

    def record_trip(self, run_id: str, doc_sha256: str, analysis: Any) -> dict[str, Any]:
        """Record a trip; a confirmed one also gets a calendar file with every segment."""
        tid = new_id("trip")
        ics_path = None
        if analysis.status != "cancelled" and analysis.segments:
            cal_dir = self.out_dir / "calendar"
            cal_dir.mkdir(parents=True, exist_ok=True)
            path = cal_dir / f"{tid}.ics"
            path.write_text(_trip_ics(tid, analysis), encoding="utf-8", newline="\r\n")
            ics_path = path.as_posix()
        self._insert(
            "trips",
            {
                "id": tid,
                "run_id": run_id,
                "doc_sha256": doc_sha256,
                "provider": analysis.provider,
                "reference": analysis.reference,
                "status": analysis.status,
                "start_date": analysis.trip_start.isoformat() if analysis.trip_start else None,
                "end_date": analysis.trip_end.isoformat() if analysis.trip_end else None,
                "travellers": ", ".join(analysis.travellers),
                "ics_path": ics_path,
                "created_at": iso(utcnow()),
            },
        )
        return {
            "trip_id": tid,
            "status": analysis.status,
            "calendar": Path(ics_path).name if ics_path else None,
        }

    def record_receipt(self, run_id: str, doc_sha256: str, analysis: Any) -> str:
        rid = new_id("rcpt")
        self._insert(
            "receipts",
            {
                "id": rid,
                "run_id": run_id,
                "doc_sha256": doc_sha256,
                "store": analysis.store,
                "purchased": analysis.purchased,
                "total_pence": pence(analysis.printed_total),
                "items_pence": pence(analysis.items_sum),
                "overcharged_pence": pence(analysis.difference),
                "created_at": iso(utcnow()),
            },
        )
        with self._lock:
            self.conn.executemany(
                "INSERT INTO receipt_items (receipt_id, store, item_key, name, unit_pence,"
                " line_pence, purchased) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        rid,
                        analysis.store.casefold(),
                        i["key"],
                        i["name"],
                        pence(i["unit"]),
                        pence(i["line"]),
                        analysis.purchased,
                    )
                    for i in analysis.items
                ],
            )
        return rid

    def last_price(self, store: str, key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT unit_pence, purchased FROM receipt_items WHERE store = ? AND item_key = ?"
            " AND unit_pence IS NOT NULL ORDER BY purchased DESC LIMIT 1",
            (store.casefold(), key),
        ).fetchone()
        return {"unit_pence": row[0], "purchased": row[1]} if row else None

    def find_payment(
        self,
        amount_pence: int,
        payee: str | Sequence[str],
        window: tuple[str, str] | None,
        bill_id: str | None = None,
        account_no: str = "",
    ) -> list[dict[str, Any]]:
        """Bank debits for exactly this amount that name the payee, dated within the bill's
        window (`window=None`: any date), oldest first, each with "match": "exact" or
        "loose" (see payee_match). A transaction counts once however many exports carry it,
        and never if another bill already used it."""
        rows = self.rows("transactions", "amount_pence = ?", (-abs(amount_pence),))
        used = {
            (r["txn_id"], r["date"], r["amount_pence"]): r["bill_id"]
            for r in self.rows("bank_matches")
        }
        hits: dict[tuple[Any, ...], dict[str, Any]] = {}
        for r in sorted(rows, key=lambda r: (r["date"] or "", r["txn_id"])):
            key = (r["txn_id"], r["date"], r["amount_pence"])
            match = payee_match(r["description"], payee, account_no)
            if key in hits or match is None:
                continue
            if key in used and used[key] != bill_id:
                continue
            if window and not (window[0] <= (r["date"] or "") <= window[1]):
                continue
            hits[key] = {**r, "match": match}
        return list(hits.values())

    def use_payment(self, txn: dict[str, Any], bill_id: str) -> bool:
        """Mark a bank debit as the payment of this bill. False if another bill has it."""
        with self._lock:
            self.conn.execute(
                "INSERT OR IGNORE INTO bank_matches (txn_id, date, amount_pence, bill_id,"
                " matched_at) VALUES (?, ?, ?, ?, ?)",
                (txn["txn_id"], txn["date"], txn["amount_pence"], bill_id, iso(utcnow())),
            )
            row = self.conn.execute(
                "SELECT bill_id FROM bank_matches WHERE txn_id = ? AND date = ? AND"
                " amount_pence = ?",
                (txn["txn_id"], txn["date"], txn["amount_pence"]),
            ).fetchone()
        return bool(row) and row[0] == bill_id

    def brief(self) -> list[dict[str, Any]]:
        order = {s: i for i, s in enumerate(BRIEF_SECTIONS)}
        items = self.rows("brief_items")
        return sorted(items, key=lambda r: (order.get(r["section"], 9), r["created_at"]))

    def write_brief_markdown(self, household_name: str) -> Path:
        titles = {
            "action_needed": "Needs you",
            "done": "Handled",
            "watch": "Keep an eye on",
            "security": "Blocked or ignored",
        }
        lines = [
            f"# Household brief: {household_name}",
            "",
            f"_Written by Hearth, {datetime.now().strftime('%d %b %Y %H:%M')}_",
            "",
        ]
        items = self.brief()
        for section in BRIEF_SECTIONS:
            chosen = [i for i in items if i["section"] == section]
            if not chosen:
                continue
            lines += [f"## {titles[section]}", ""]
            for i in chosen:
                lines.append(f"- **{i['title']}** {i['body']}")
            lines.append("")
        path = self.out_dir / "brief.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines), encoding="utf-8")
        return path


def _ics_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _trip_ics(uid: str, analysis: Any) -> str:
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    booking = analysis.reference or ""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Hearth//Household admin agent//EN"]
    for n, seg in enumerate(analysis.segments, start=1):
        fmt = "%Y%m%dT%H%M%S" if seg.has_time else "%Y%m%d"
        tag = "" if seg.has_time else ";VALUE=DATE"
        lines += [
            "BEGIN:VEVENT",
            f"UID:{uid}-{n}@hearth.local",
            f"DTSTAMP:{stamp}",
            f"DTSTART{tag}:{seg.start.strftime(fmt)}",
        ]
        if seg.end:
            lines.append(f"DTEND{tag}:{seg.end.strftime(fmt)}")
        lines += [
            f"SUMMARY:{_ics_escape(seg.title)}",
            "DESCRIPTION:" + _ics_escape(f"{analysis.provider} booking {booking}"),
            "END:VEVENT",
        ]
    lines += ["END:VCALENDAR", ""]
    return "\n".join(lines)


def _ics(uid: str, due: date, title: str, note: str) -> str:
    stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
    return "\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Hearth//Household admin agent//EN",
            "BEGIN:VEVENT",
            f"UID:{uid}@hearth.local",
            f"DTSTAMP:{stamp}",
            f"DTSTART;VALUE=DATE:{due.strftime('%Y%m%d')}",
            f"SUMMARY:{_ics_escape(title)}",
            f"DESCRIPTION:{_ics_escape(note)}",
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            "TRIGGER:-PT9H",
            f"DESCRIPTION:{_ics_escape(title)}",
            "END:VALARM",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
