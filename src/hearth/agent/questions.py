"""Ask, then carry on: when a document is unclear, Hearth asks one plain question and
finishes the job by itself once the household answers.

Instead of guessing, or stopping with "needs you", the run pauses with a question that
has fixed choices. The document is not marked as handled. When the household answers
(dashboard or `hearth answer`), a new run picks up the facts already read from the
document (no second model read), applies the answer in code, and carries on: plan,
act, verify.

Two questions exist, both decided by code from the analysis:

- which_current_plan: a renewal letter does not say which plan the household is on,
  so the saving cannot be worked out. The choices are the plans in the letter.
- confirm_account: the supplier is ours but the account reference is not the one on
  file. "Yes" is remembered for that reference, so the next letter just works. "No"
  files the document, and later letters with that reference are filed too.

An answer must be one of the choices; anything else is refused.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any

from hearth.clock import iso, new_id, utcnow
from hearth.household import norm_ref

YES, NO = "Yes", "No"


@dataclass
class Question:
    kind: str
    prompt: str
    options: list[str]
    context: dict[str, Any] = field(default_factory=dict)


def question_for(
    doc_type: str, analysis: Any, facts: Any, answered: dict[str, str]
) -> Question | None:
    """The one question that would let Hearth finish this document, if any."""
    if doc_type not in ("renewal_offer", "bill") or analysis is None:
        return None
    codes = {f.code: f for f in getattr(analysis, "findings", [])}
    account = getattr(analysis, "account", None)
    uncertain = codes.get("account_match_uncertain")
    reference = getattr(facts, "account_reference", None)
    if (
        "confirm_account" not in answered
        and account is not None
        and uncertain is not None
        and uncertain.severity == "error"
        and reference
    ):
        what = "renewal letter" if doc_type == "renewal_offer" else "bill"
        return Question(
            "confirm_account",
            f"Is this {account.display} {what} (reference {reference}) about your account"
            f" {account.account}?",
            [YES, NO],
            {"account_key": account.key, "reference": reference},
        )
    if (
        doc_type == "renewal_offer"
        and "which_current_plan" not in answered
        and "current_plan_unknown" in codes
        and not any(f.severity == "error" for f in codes.values())
    ):
        plans = getattr(analysis, "plans", [])
        names = [p.name for p in plans]
        # Ask only when the answer can settle it: some plan must be costable and eligible.
        if len(names) >= 2 and any(p.eligible for p in plans):
            supplier = account.display if account else "this supplier"
            return Question(
                "which_current_plan",
                f"Which {supplier} plan are you on now?",
                names,
                {"account_key": account.key if account else None},
            )
    return None


def apply_answers(doc_type: str, facts: Any, answers: dict[str, str]) -> Any:
    """Household answers become facts, applied in code before the figures are checked."""
    plan = answers.get("which_current_plan")
    if doc_type == "renewal_offer" and plan and facts is not None:
        plans = [p.model_copy(update={"is_current": p.name == plan or None}) for p in facts.plans]
        facts = facts.model_copy(update={"current_plan_name": plan, "plans": plans})
    return facts


SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (
    id TEXT PRIMARY KEY, run_id TEXT NOT NULL, sha256 TEXT NOT NULL, path TEXT NOT NULL,
    kind TEXT NOT NULL, prompt TEXT NOT NULL, options_json TEXT NOT NULL,
    context_json TEXT NOT NULL, extraction_json TEXT NOT NULL, status TEXT NOT NULL,
    answer TEXT, created_at TEXT NOT NULL, answered_at TEXT, answered_by TEXT
);
CREATE TABLE IF NOT EXISTS account_aliases (
    reference TEXT PRIMARY KEY, account_key TEXT NOT NULL, added_at TEXT NOT NULL
);
"""


class QuestionError(ValueError):
    pass


class QuestionStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._lock = threading.Lock()
        conn.executescript(SCHEMA)

    def ask(
        self,
        run_id: str,
        sha: str,
        path: str,
        q: Question,
        extraction: dict[str, Any],
    ) -> str:
        qid = new_id("q")
        with self._lock:
            # A newer question about the same document replaces an unanswered older one.
            self.conn.execute(
                "UPDATE questions SET status = 'replaced' WHERE sha256 = ? AND status = 'pending'",
                (sha,),
            )
            self.conn.execute(
                "INSERT INTO questions (id, run_id, sha256, path, kind, prompt, options_json,"
                " context_json, extraction_json, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
                (
                    qid,
                    run_id,
                    sha,
                    path,
                    q.kind,
                    q.prompt,
                    json.dumps(q.options),
                    json.dumps(q.context),
                    json.dumps(extraction, default=str),
                    iso(utcnow()),
                ),
            )
        return qid

    def _row(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["options"] = json.loads(d.pop("options_json"))
        d["context"] = json.loads(d.pop("context_json"))
        d["extraction"] = json.loads(d.pop("extraction_json"))
        return d

    def get(self, qid: str) -> dict[str, Any]:
        row = self.conn.execute("SELECT * FROM questions WHERE id = ?", (qid,)).fetchone()
        if row is None:
            raise QuestionError(f"no question {qid}")
        return self._row(row)

    def pending(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT * FROM questions WHERE status = 'pending' ORDER BY created_at"
        ).fetchall()
        return [self._row(r) for r in rows]

    def answers_for(self, sha: str) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT kind, answer FROM questions WHERE sha256 = ? AND status = 'answered'"
            " ORDER BY answered_at",
            (sha,),
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def answer(self, qid: str, answer: str, by: str) -> dict[str, Any]:
        q = self.get(qid)
        if q["status"] != "pending":
            raise QuestionError(f"{qid} is {q['status']}, not waiting for an answer")
        chosen = next((o for o in q["options"] if o.casefold() == answer.strip().casefold()), None)
        if chosen is None:
            raise QuestionError(f"answer with one of: {', '.join(q['options'])}")
        with self._lock:
            self.conn.execute(
                "UPDATE questions SET status = 'answered', answer = ?, answered_at = ?,"
                " answered_by = ? WHERE id = ? AND status = 'pending'",
                (chosen, iso(utcnow()), by, qid),
            )
            if q["kind"] == "confirm_account":
                ctx = q["context"]
                self.conn.execute(
                    "INSERT OR REPLACE INTO account_aliases (reference, account_key, added_at)"
                    " VALUES (?, ?, ?)",
                    (
                        norm_ref(ctx["reference"]),
                        ctx["account_key"] if chosen == YES else "",
                        iso(utcnow()),
                    ),
                )
        return self.get(qid)

    def aliases(self) -> dict[str, str]:
        return {
            r[0]: r[1]
            for r in self.conn.execute("SELECT reference, account_key FROM account_aliases")
        }
