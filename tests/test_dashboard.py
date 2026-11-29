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
    return TestClient(
        create_dashboard(s, ScriptedLLM(FakeModel()), True, "", allowed_hosts=["testserver"])
    ), s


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
        assert client.post("/api/resume", json={}, headers=token).status_code == 400
        assert client.get("/api/state").json()["kill"] is not None, "no reason, no resume"
        resumed = client.post("/api/resume", json={"reason": "checked"}, headers=token)
        assert resumed.json() == {"cleared": True}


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

        # Every run says how many steps Hearth took and how many needed a person.
        state = client.get("/api/state").json()
        docs = [r for r in state["runs"] if r["kind"] != "approved_action"]
        assert all(r["steps"] >= 5 and r["human"] == 0 for r in docs), docs
        approved = next(r for r in state["runs"] if r["kind"] == "approved_action")
        assert approved["human"] >= 1, "the approval itself is counted as a human step"
        assert state["totals"]["steps"] > state["totals"]["human_steps"] >= 1

        # Follow up now, as if it were a week before the renewals.
        assert client.post("/api/followups", json={}).status_code == 403, "token required"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            res = client.post("/api/followups", json={"as_of": "2027-01-03"}, headers=token)
            if res.status_code == 200:
                break
            time.sleep(0.3)  # the hourly loop may be busy for a moment
        assert res.json() == {"started": True, "as_of": "2027-01-03"}
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            follow = [
                r for r in client.get("/api/state").json()["runs"] if r["kind"] == "follow_up"
            ]
            if len(follow) >= 2 and all(r["status"] != "running" for r in follow):
                break
            time.sleep(0.3)
        assert sorted(r["status"] for r in follow) == ["needs_human", "needs_human"], follow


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


def test_rules_and_batch_approval_from_the_page(settings, home):
    client, s = _client(settings, home)
    with client:
        token = {"X-Hearth-Token": _token(client)}
        assert client.post("/api/demo", headers=token).status_code == 200
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            state = client.get("/api/state").json()
            if len(state["approvals"]) >= 3 and not state["busy"]:
                break
            time.sleep(0.3)
        pay = next(a for a in state["approvals"] if a["tool"] == "bank_pay_bill")
        made = client.post("/api/rules", json={"approval_id": pay["id"]}, headers=token)
        assert made.status_code == 200, made.text
        rule = made.json()["rule"]
        assert rule["max"] == "35.00", "half as much again as 21.60, rounded up to 5"
        assert [r["id"] for r in client.get("/api/state").json()["rules"]] == [rule["id"]]
        assert {a["tool"] for a in client.get("/api/state").json()["autonomy"]} >= {"bank_pay_bill"}
        assert client.post(f"/api/rules/{rule['id']}/revoke", headers=token).status_code == 200
        assert client.get("/api/state").json()["rules"] == []

        others = [a["id"] for a in state["approvals"] if a["tool"] != "bank_pay_bill"]
        batch = client.post("/api/approvals/batch", json={"ids": others}, headers=token).json()
        assert batch["approved"] == others and batch["failed"] == {}


def test_the_page_script_parses():
    """The dashboard's JavaScript is checked for syntax errors (needs Node; CI has it)."""
    import shutil as _sh
    import subprocess

    import pytest

    node = _sh.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = REPO / "src" / "hearth" / "dashboard" / "static" / "app.js"
    done = subprocess.run([node, "--check", str(script)], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


def test_live_monitoring_and_the_guards_around_it(settings, home):
    """DNS rebinding, big approvals, loop heartbeats, the control log and trends."""
    from hearth.runtime.services import Services

    client, s = _client(settings, home)
    with client:
        token = {"X-Hearth-Token": _token(client)}
        rebound = client.get("/", headers={"host": "attacker.example"})
        assert rebound.status_code == 400, "a page on another name never gets the token"

        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            health = client.get("/healthz").json()
            if health["ok"]:
                break
            time.sleep(0.3)
        loops = {r["loop"]: r["state"] for r in health["loops"]}
        assert health["ok"] and health["kill_switch"] == "armed", health
        assert {"inbox watcher", "kill switch watcher", "follow-ups", "alerts"} <= set(loops)

        svc = Services.build(s)
        big = svc.approvals.request(
            "run_x", "test_pay", {"payee": "larkfield-mobile", "amount": "150.00"}, "t", "t"
        )
        url = f"/api/approvals/{big.id}/approve"
        assert client.post(url, headers=token).status_code == 428, "one click is not enough"
        assert client.post(url, json={"amount": "15.00"}, headers=token).status_code == 428
        assert client.post(url, json={"amount": "£150"}, headers=token).status_code == 200
        batch = client.post("/api/approvals/batch", json={"ids": [big.id]}, headers=token)
        assert batch.json()["approved"] == []

        client.post("/api/kill", json={"reason": "looking"}, headers=token)
        client.post("/api/resume", json={"reason": "all fine"}, headers=token)
        control = client.get("/api/state").json()["control"]
        assert control["ok"] and [e["type"] for e in control["events"]] == [
            "kill_cleared",
            "kill_engaged",
        ]
        assert control["events"][0]["reason"] == "all fine"

        days = client.get("/api/trends?days=14").json()["days"]
        assert len(days) == 14 and set(days[0]) >= {"runs", "human", "failed", "tokens"}


def test_a_script_driving_the_dashboard_is_credited_as_a_script(settings, home, monkeypatch):
    """HEARTH_DASHBOARD_ACTOR=script:<name> (a recording script clicking for a person): the
    kill, the resume and every decision are credited to that script, never to a person."""
    from hearth.config import load_settings
    from hearth.runtime.control import ControlLog, control_path

    monkeypatch.setenv("HEARTH_DASHBOARD_ACTOR", "script:video-take")
    assert load_settings(home).dashboard_actor == "script:video-take"
    monkeypatch.setenv("HEARTH_DASHBOARD_ACTOR", "a person, honest")
    assert load_settings(home).dashboard_actor == "human:dashboard", "anything else: the default"

    client, s = _client(dataclasses.replace(settings, dashboard_actor="script:video-take"), home)
    with client:
        token = {"X-Hearth-Token": _token(client)}
        client.post("/api/kill", json={"reason": "recording"}, headers=token)
        client.post("/api/resume", json={"reason": "carry on"}, headers=token)
    records = ControlLog(control_path(s), s.traces_dir).records()
    assert [(r["type"], r["data"]["by"]) for r in records] == [
        ("kill_engaged", "script:video-take"),
        ("kill_cleared", "script:video-take"),
    ]
    assert all(r["actor"] != "human" for r in records)
