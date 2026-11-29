"""Approvals for irreversible actions.

The planner can only *ask* (approvals.request). A human approves with
`hearth approve <id>` or the dashboard. The approval is bound to the SHA-256 of
the exact tool name and arguments, signed with HMAC using a secret the model
never sees, valid for a limited time, and consumed by exactly one call. Change
one character of the arguments and it no longer matches.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from hearth.clock import Clock, iso, new_id, parse_iso, utcnow
from hearth.jsonutil import canonical_json, sha256_hex

REQUEST_TTL = timedelta(hours=24)


class ApprovalError(RuntimeError):
    pass


def args_digest(tool: str, args: dict[str, Any]) -> str:
    return sha256_hex(canonical_json({"tool": tool, "args": args}))


@dataclass(frozen=True)
class Approval:
    id: str
    run_id: str
    tool: str
    digest: str
    display: str
    args_json: str | None
    why: str
    status: str
    created_at: str
    expires_at: str
    decided_at: str | None
    decided_by: str | None
    used_at: str | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Approval:
        return cls(**{k: row[k] for k in cls.__dataclass_fields__})

    @property
    def args(self) -> dict[str, Any]:
        """The exact arguments that were approved (what will be executed)."""
        return json.loads(self.args_json) if self.args_json else {}


class ApprovalStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        secret: str | None,
        ttl: timedelta = timedelta(minutes=60),
        now: Clock = utcnow,
    ):
        self._conn = conn
        self._secret = secret.encode("utf-8") if secret else None
        self._ttl = ttl
        self._now = now
        self._lock = threading.Lock()
        # Told of every decision (approved, denied, lapsed), after it is stored: Services
        # writes it to the hash-chained control log.
        self.on_decision: Callable[[Approval, str, str], object] | None = None

    def _decided(self, approval: Approval, decision: str, by: str) -> Approval:
        if self.on_decision is not None:
            self.on_decision(approval, decision, by)
        return approval

    # --- planner side ---------------------------------------------------------

    def request(
        self, run_id: str, tool: str, args: dict[str, Any], why: str, display: str
    ) -> Approval:
        """Queue an approval. Asking twice for the same call returns the same request."""
        digest = args_digest(tool, args)
        now = self._now()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE digest = ? AND status IN ('pending', 'approved')"
                " AND used_at IS NULL AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                (digest, iso(now)),
            ).fetchone()
            if row is not None:
                return Approval.from_row(row)
            approval_id = new_id("apr", now)
            self._conn.execute(
                "INSERT INTO approvals (id, run_id, tool, digest, display, args_json, why, status,"
                " created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    approval_id,
                    run_id,
                    tool,
                    digest,
                    display,
                    canonical_json(args),
                    why,
                    iso(now),
                    iso(now + REQUEST_TTL),
                ),
            )
        return self.get(approval_id)

    # --- human side -----------------------------------------------------------

    def approve(self, approval_id: str, by: str = "human") -> Approval:
        if self._secret is None:
            raise ApprovalError("HEARTH_APPROVAL_SECRET is not set: run `hearth init`")
        now = self._now()
        with self._lock:
            current = self._require(approval_id)
            if current.status != "pending":
                raise ApprovalError(f"{approval_id} is {current.status}, not pending")
            if parse_iso(current.expires_at) <= now:
                raise ApprovalError(f"{approval_id} expired at {current.expires_at}")
            expires = iso(now + self._ttl)
            token = self._sign(approval_id, current.digest, expires)
            self._conn.execute(
                "UPDATE approvals SET status = 'approved', decided_at = ?, decided_by = ?,"
                " expires_at = ?, token = ? WHERE id = ? AND status = 'pending'",
                (iso(now), by, expires, token, approval_id),
            )
        return self._decided(self.get(approval_id), "approved", by)

    def deny(self, approval_id: str, by: str = "human") -> Approval:
        with self._lock:
            current = self._require(approval_id)
            if current.status not in ("pending", "approved"):
                raise ApprovalError(f"{approval_id} is {current.status}")
            self._conn.execute(
                "UPDATE approvals SET status = 'denied', decided_at = ?, decided_by = ?,"
                " token = NULL WHERE id = ?",
                (iso(self._now()), by, approval_id),
            )
        return self._decided(self.get(approval_id), "denied", by)

    def lapse(self, approval_id: str, by: str = "code:follow-up") -> Approval:
        """A pending request nobody decided on in time: it can never be approved now."""
        with self._lock:
            current = self._require(approval_id)
            if current.status != "pending":
                raise ApprovalError(f"{approval_id} is {current.status}, not pending")
            self._conn.execute(
                "UPDATE approvals SET status = 'expired', decided_at = ?, decided_by = ?,"
                " token = NULL WHERE id = ? AND status = 'pending'",
                (iso(self._now()), by, approval_id),
            )
        return self._decided(self.get(approval_id), "lapsed", by)

    # --- executor side --------------------------------------------------------

    def consume(self, tool: str, args: dict[str, Any]) -> Approval | None:
        """Use up the approval for exactly this call. None if there is no valid one."""
        if self._secret is None:
            return None
        digest = args_digest(tool, args)
        now = self._now()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE digest = ? AND tool = ? AND status = 'approved'"
                " AND used_at IS NULL",
                (digest, tool),
            ).fetchall()
            for row in rows:
                if parse_iso(row["expires_at"]) <= now:
                    continue
                expected = self._sign(row["id"], row["digest"], row["expires_at"])
                if not row["token"] or not hmac.compare_digest(row["token"], expected):
                    continue
                cur = self._conn.execute(
                    "UPDATE approvals SET status = 'used', used_at = ?"
                    " WHERE id = ? AND used_at IS NULL AND status = 'approved'",
                    (iso(now), row["id"]),
                )
                if cur.rowcount == 1:
                    return self.get(row["id"])
        return None

    def void_open(self, reason: str = "kill switch") -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE approvals SET status = 'void', decided_at = ?, decided_by = ?, token = NULL"
                " WHERE status IN ('pending', 'approved') AND used_at IS NULL",
                (iso(self._now()), reason),
            )
        return cur.rowcount

    # --- reading --------------------------------------------------------------

    def get(self, approval_id: str) -> Approval:
        return self._require(approval_id)

    def list(self, status: str | None = None) -> list[Approval]:
        if status:
            rows = self._conn.execute(
                "SELECT * FROM approvals WHERE status = ? ORDER BY created_at", (status,)
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM approvals ORDER BY created_at").fetchall()
        return [Approval.from_row(r) for r in rows]

    def _require(self, approval_id: str) -> Approval:
        row = self._conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
        if row is None:
            raise ApprovalError(f"no approval {approval_id}")
        return Approval.from_row(row)

    def _sign(self, approval_id: str, digest: str, expires_at: str) -> str:
        assert self._secret is not None
        msg = f"{approval_id}|{digest}|{expires_at}|approved".encode()
        return hmac.new(self._secret, msg, hashlib.sha256).hexdigest()
