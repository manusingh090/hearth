"""The dashboard: state, live trace reading, the token guard, kill and resume, demo."""

import dataclasses
import re
import shutil
import time
from datetime import date

from fastapi.testclient import TestClient

from hearth.dashboard.server import create_dashboard
from hearth.llm import ScriptedLLM

from .conftest import REPO
from .fake_model import FakeModel
from .test_agent_e2e import _free_port


def _client(settings, home):
    shutil.copytree(REPO / "fixtures", home / "fixtures")
    s = dataclasses.replace(
        settings, llm_mode="live", sandbox_port=_free_port(), today=date(2026, 11, 28)
    )
    return TestClient(create_dashboard(s, ScriptedLLM(FakeModel()), True, "")), s


def _token(client):
    return re.search(r'name="hearth-token" content="([^"]+)"', client.get("/").text).group(1)


def test_page_state_and_token_guard(settings, home):
    client, s = _client(settings, home)
    with client:
        page = client.get("/")
        assert page.status_code == 200 and "Kill switch" in page.text
        state = client.get("/api/state").json()
        assert state["household"] == "Fenwick household" and state["kill"] is None
        assert client.post("/api/kill", json={}).status_code == 403, "no token, no kill"
        assert (
            client.post("/api/kill", json={}, headers={"X-Hearth-Token": "wrong"}).status_code
            == 403
        )

        token = {"X-Hearth-Token": _token(client)}
        assert client.post("/api/kill", json={"reason": "test"}, headers=token).status_code == 200
        assert (s.home / "KILL").exists()
        assert client.get("/api/state").json()["kill"]["reason"] == "test"
        assert client.post("/api/demo", headers=token).status_code == 409, "no demo while killed"
        assert client.post("/api/resume", headers=token).json() == {"cleared": True}


def test_demo_runs_and_approval_can_be_given_from_the_page(settings, home):
    client, s = _client(settings, home)
    with client:
        token = {"X-Hearth-Token": _token(client)}
        started = client.post("/api/demo", headers=token).json()["started"]
        assert len(started) == 4
        deadline = time.monotonic() + 60
        state = client.get("/api/state").json()
        while time.monotonic() < deadline:
            state = client.get("/api/state").json()
            finished = [r for r in state["runs"] if r["status"] != "running"]
            if len(finished) >= 4 and not state["busy"]:
                break
            time.sleep(0.3)
        statuses = sorted(r["status"] for r in state["runs"])
        assert statuses.count("awaiting_approval") == 3, statuses
        assert len(state["approvals"]) == 3
        assert state["totals"]["hidden_blocks"] >= 2

        run = state["runs"][0]
        detail = client.get(f"/api/runs/{run['id']}").json()
        assert detail["chain"]["ok"] and detail["events"][0]["type"] == "run_started"

        pay = next(a for a in state["approvals"] if a["tool"] == "bank_pay_bill")
        assert client.post(f"/api/approvals/{pay['id']}/approve", headers=token).status_code == 200
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if any(
                r["kind"] == "approved_action" and r["status"] == "done"
                for r in client.get("/api/state").json()["runs"]
            ):
                break
            time.sleep(0.3)
        else:
            raise AssertionError("approved payment did not run")


def test_dropping_a_document_puts_it_in_the_inbox(settings, home):
    import base64

    client, s = _client(settings, home)
    with client:
        token = {"X-Hearth-Token": _token(client)}
        body = {
            "name": "../../evil/bill.txt",
            "data_b64": base64.b64encode(b"Total due 1.00").decode(),
        }
        assert client.post("/api/inbox", json=body).status_code == 403, "token required"
        saved = client.post("/api/inbox", json=body, headers=token).json()["saved"]
        assert saved == "bill.txt", "path parts are stripped"
        assert (s.inbox_dir / "bill.txt").read_bytes() == b"Total due 1.00"
        again = client.post("/api/inbox", json=body, headers=token).json()["saved"]
        assert again == "bill-1.txt", "never overwrites"
        bad = {"name": "run.exe", "data_b64": base64.b64encode(b"MZ").decode()}
        assert client.post("/api/inbox", json=bad, headers=token).status_code == 422
        page = client.get("/").text
        assert "/static/app.js?v=" in page and "/static/style.css?v=" in page
