"""The sandbox: a local stand-in for supplier websites, a bank and a mail server.

Hearth acts on this, never on real systems. State is kept in out/sandbox/state.json
so a separate process (for example `hearth approve`) sees the same quotes.

Faults for testing, from HEARTH_FAULTS: portal_down (every call 503),
portal_flaky (first call to each endpoint 503), portal_slow (5 s delay).
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import threading
import time
import tomllib
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict


class QuoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account: str
    plan: str


class PaymentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payee: str
    amount: Decimal
    reference: str
    key: str | None = None  # idempotency key: the same key never pays twice


class MailIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: str
    subject: str
    body: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


class SandboxState:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {"quotes": {}, "payments": [], "mail": [], "switches": []}
        if path.exists():
            self.data.update(json.loads(path.read_text(encoding="utf-8")))

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)

    def reload(self) -> None:
        if self.path.exists():
            self.data.update(json.loads(self.path.read_text(encoding="utf-8")))


def annual_cost(plan: dict[str, Any], annual_kwh: float | None) -> Decimal | None:
    if plan.get("unit_rate_p") is not None and annual_kwh:
        unit = Decimal(str(plan["unit_rate_p"])) * Decimal(str(annual_kwh)) / 100
        standing = Decimal(str(plan["standing_p"])) * 365 / 100
        return unit + standing
    if plan.get("monthly_price") is not None:
        return Decimal(str(plan["monthly_price"])) * 12
    return None


def create_app(
    catalog_path: Path, state_path: Path, faults: frozenset[str] = frozenset()
) -> FastAPI:
    catalog = tomllib.loads(Path(catalog_path).read_text(encoding="utf-8"))
    state = SandboxState(Path(state_path))
    app = FastAPI(title="Hearth sandbox (fictional suppliers, bank and mail)")
    seen: set[str] = set()

    @app.middleware("http")
    async def inject_faults(request: Request, call_next):  # type: ignore[no-untyped-def]
        key = f"{request.method} {request.url.path}"
        if request.url.path != "/health":
            if "portal_down" in faults:
                return JSONResponse({"detail": "service unavailable (fault injection)"}, 503)
            if "portal_flaky" in faults and key not in seen:
                seen.add(key)
                return JSONResponse({"detail": "temporarily unavailable (fault injection)"}, 503)
            if "portal_slow" in faults:
                await asyncio.sleep(5)
        state.reload()
        return await call_next(request)

    def supplier(key: str) -> dict[str, Any]:
        found = catalog.get("suppliers", {}).get(key)
        if found is None:
            raise HTTPException(404, f"no supplier {key}")
        return found

    def account(sup: dict[str, Any], number: str) -> dict[str, Any]:
        acct = sup.get("accounts", {}).get(number)
        if acct is None:
            raise HTTPException(404, "account not found")
        return acct

    def describe(sup: dict[str, Any], acct: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for p in sup.get("plans", []):
            cost = annual_cost(p, acct.get("annual_kwh"))
            out.append({**p, "annual_estimate": _money(cost) if cost is not None else None})
        return out

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "sandbox": "hearth"}

    @app.get("/s/{key}/accounts/{number}")
    def get_account(key: str, number: str) -> dict[str, Any]:
        sup = supplier(key)
        acct = account(sup, number)
        return {
            "supplier": sup["name"],
            "account": number,
            "holder": acct.get("holder"),
            "current_plan": acct.get("current_plan"),
            "annual_kwh": acct.get("annual_kwh"),
            "plans": describe(sup, acct),
        }

    @app.post("/s/{key}/quotes", status_code=201)
    def create_quote(key: str, body: QuoteIn) -> dict[str, Any]:
        sup = supplier(key)
        acct = account(sup, body.account)
        plan = next((p for p in sup.get("plans", []) if p["name"] == body.plan), None)
        if plan is None:
            raise HTTPException(422, f"no plan named {body.plan!r}")
        if plan["name"] == acct.get("current_plan"):
            raise HTTPException(409, "that is already the current plan")
        cost = annual_cost(plan, acct.get("annual_kwh"))
        quote = {
            "quote_id": "q_" + secrets.token_hex(4),
            "supplier": key,
            "account": body.account,
            "plan": plan["name"],
            "annual_estimate": _money(cost) if cost is not None else None,
            "contract_months": plan.get("contract_months"),
            "status": "draft",
            "created_at": _now(),
            "expires_on": (date.today() + timedelta(days=14)).isoformat(),
        }
        state.data["quotes"][quote["quote_id"]] = quote
        state.save()
        return quote

    def get_q(key: str, quote_id: str) -> dict[str, Any]:
        quote = state.data["quotes"].get(quote_id)
        if quote is None or quote["supplier"] != key:
            raise HTTPException(404, "quote not found")
        return quote

    @app.get("/s/{key}/quotes/{quote_id}")
    def read_quote(key: str, quote_id: str) -> dict[str, Any]:
        return get_q(key, quote_id)

    @app.delete("/s/{key}/quotes/{quote_id}")
    def cancel_quote(key: str, quote_id: str) -> dict[str, Any]:
        quote = get_q(key, quote_id)
        if quote["status"] != "draft":
            raise HTTPException(409, f"quote is {quote['status']}")
        quote["status"] = "cancelled"
        state.save()
        return quote

    @app.post("/s/{key}/quotes/{quote_id}/confirm")
    def confirm_quote(key: str, quote_id: str) -> dict[str, Any]:
        quote = get_q(key, quote_id)
        if quote["status"] != "draft":
            raise HTTPException(409, f"quote is {quote['status']}")
        quote["status"] = "confirmed"
        quote["confirmed_at"] = _now()
        quote["switch_reference"] = "SW-" + secrets.token_hex(3).upper()
        state.data["switches"].append({"quote_id": quote_id, "at": quote["confirmed_at"]})
        state.save()
        return quote

    @app.get("/bank/payments/by-key/{key}")
    def payment_by_key(key: str) -> dict[str, Any]:
        for p in state.data["payments"]:
            if p.get("key") == key:
                return p
        raise HTTPException(404, "no payment with that key")

    @app.post("/bank/payments", status_code=201)
    def pay(body: PaymentIn) -> dict[str, Any]:
        if body.key:
            for p in state.data["payments"]:
                if p.get("key") == body.key:
                    return p | {"repeat": True}  # already paid: never twice
        if body.payee not in catalog.get("bank", {}).get("payees", []):
            raise HTTPException(422, "unknown payee")
        if body.amount <= 0:
            raise HTTPException(422, "amount must be positive")
        payment = {
            "payment_id": "p_" + secrets.token_hex(4),
            "payee": body.payee,
            "amount": _money(body.amount),
            "reference": body.reference,
            "key": body.key,
            "status": "paid",
            "at": _now(),
        }
        state.data["payments"].append(payment)
        state.save()
        return payment

    @app.post("/mail/send", status_code=201)
    def send(body: MailIn) -> dict[str, Any]:
        msg = {
            "message_id": "m_" + secrets.token_hex(4),
            **body.model_dump(),
            "at": _now(),
            "delivered_to": "sandbox mailbox only",
        }
        state.data["mail"].append(msg)
        state.save()
        return msg

    @app.get("/sandbox/state")
    def dump() -> dict[str, Any]:
        return state.data

    return app


class SandboxServer:
    """Runs the sandbox in a background thread for the life of one process."""

    def __init__(self, app: FastAPI, port: int):
        self.port = port
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
        )
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            self.server.run()
        except (SystemExit, OSError):  # could not bind: start() reports it
            pass

    def start(self, timeout: float = 10.0) -> None:
        self.thread.start()
        deadline = time.monotonic() + timeout
        while not self.server.started:
            if time.monotonic() > deadline or not self.thread.is_alive():
                raise RuntimeError(f"sandbox did not start on port {self.port}")
            time.sleep(0.05)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


def is_running(port: int) -> bool:
    try:
        resp = httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0, trust_env=False)
        return resp.status_code == 200 and resp.json().get("sandbox") == "hearth"
    except (httpx.HTTPError, ValueError):
        return False


def _port_free(port: int) -> bool:
    import socket

    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def ensure_running(
    home: Path, port: int, faults: frozenset[str] = frozenset()
) -> SandboxServer | None:
    """Start the sandbox in this process unless one is already listening. Returns the
    server we started (so the caller can stop it), or None if one was already running."""
    if is_running(port):
        return None
    app = create_app(
        home / "fixtures" / "sandbox" / "catalog.toml",
        home / "out" / "sandbox" / "state.json",
        faults,
    )
    server = SandboxServer(app, port)
    try:
        if not _port_free(port):
            raise RuntimeError(f"sandbox did not start on port {port}")
        server.start()
    except RuntimeError:
        # Another Hearth may have started it a moment ago (two runs at once): use that one.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if is_running(port):
                return None
            time.sleep(0.1)
        raise
    return server
