"""The KILL file and the control log agree: a kill made by creating the file is logged,
and deleting the file is not a resume. Only `hearth resume --reason` is."""

import pytest

from hearth.app import SetupNeeded, reset_state
from hearth.runtime.control import control_path
from hearth.runtime.services import Services


@pytest.fixture
def two(settings):
    """Two Hearth processes on one home: the dashboard and a terminal."""
    return Services.build(settings), Services.build(settings)


def _types(svc):
    return [r["type"] for r in svc.control.records()]


def test_a_kill_file_made_by_hand_is_logged_once(settings, two):
    dashboard, terminal = two
    (settings.home / "KILL").write_text("", encoding="utf-8")  # `touch KILL`, no content
    assert dashboard.kill.engaged() and terminal.kill.engaged()
    records = dashboard.control.records()
    assert [r["type"] for r in records] == ["kill_engaged"], "logged once, not by each process"
    assert records[0]["data"]["by"] == "file"
    assert records[0]["data"]["made_by"] == "a KILL file created outside Hearth"
    assert dashboard.verify_trace(control_path(settings)).ok


def test_a_kill_file_made_while_nothing_runs_is_logged_at_start(settings):
    (settings.home / "KILL").write_text('{"reason": "going on holiday"}', encoding="utf-8")
    svc = Services.build(settings)
    assert svc.kill.engaged()
    [record] = svc.control.records()
    assert record["type"] == "kill_engaged" and record["data"]["by"] == "file"
    assert record["data"]["reason"] == "going on holiday"


def test_deleting_the_kill_file_is_not_a_resume(settings, two):
    dashboard, terminal = two
    dashboard.stop("something looks wrong", by="human:dashboard")
    assert terminal.kill.engaged()
    (settings.home / "KILL").unlink()

    assert dashboard.kill.engaged(), "still stopped"
    assert terminal.kill.engaged(), "and stopped in the other process too"
    assert (settings.home / "KILL").exists(), "the file is put back"
    assert _types(dashboard) == ["kill_engaged", "kill_file_removed"], "logged once"
    removed = dashboard.control.records()[-1]["data"]
    assert removed["reason"] == "KILL file removed without a resume; still stopped"
    assert removed["kill_reason"] == "something looks wrong"
    with pytest.raises(SetupNeeded):
        reset_state(settings)

    # A person resumes, with a reason: then it is over, in both processes.
    assert terminal.resume("checked the runs", by="human:cli")
    assert not dashboard.kill.engaged() and not terminal.kill.engaged()
    assert _types(dashboard) == ["kill_engaged", "kill_file_removed", "kill_cleared"]
    assert dashboard.verify_trace(control_path(settings)).ok


def test_a_kill_file_deleted_while_nothing_runs_is_put_back_at_start(settings):
    Services.build(settings).stop("stopped for the night", by="human:cli")
    (settings.home / "KILL").unlink()
    with pytest.raises(SetupNeeded):
        reset_state(settings)  # the log still says stopped

    svc = Services.build(settings)
    assert svc.kill.engaged() and (settings.home / "KILL").exists()
    assert svc.kill.info()["reason"] == "stopped for the night"
    assert _types(svc) == ["kill_engaged", "kill_file_removed"]
    assert svc.resume("morning: all fine", by="human:cli")
    assert not (settings.home / "KILL").exists()
    assert not Services.build(settings).kill.engaged()


def test_a_resume_in_another_process_resumes_this_one(settings, two):
    """The dashboard is stopped, `hearth resume` runs in a terminal: the resume is logged
    before the file goes, so the dashboard finds it and starts again too."""
    dashboard, terminal = two
    dashboard.stop("stopped on the dashboard", by="human:dashboard")
    assert terminal.kill.engaged()
    assert terminal.resume("looked at it", by="human:cli")
    assert not dashboard.kill.engaged(), "cleared here too"
    assert _types(dashboard) == ["kill_engaged", "kill_cleared"]
    terminal.stop("stopped again from the terminal", by="human:cli")
    assert dashboard.kill.engaged(), "and a new kill is seen again"
    assert _types(dashboard) == ["kill_engaged", "kill_cleared", "kill_engaged"]


def test_resume_without_a_kill_logs_nothing(settings):
    svc = Services.build(settings)
    assert svc.resume("just checking", by="human:cli") is False
    assert svc.control.records() == []


def test_a_kill_from_another_process_is_timed_from_the_kill_itself(tmp_path):
    """The stop is measured from when the kill was pulled (the KILL file's time), so the
    other process's polling delay is in the number, not only the time after noticing."""
    import json
    from datetime import timedelta

    from hearth.clock import iso, utcnow
    from hearth.runtime.killswitch import KillSwitch

    pulled = iso(utcnow() - timedelta(milliseconds=150))
    (tmp_path / "KILL").write_text(json.dumps({"ts": pulled, "reason": "x"}), encoding="utf-8")
    here = KillSwitch(tmp_path)
    assert here.engaged()
    assert here.ms_since_trip() >= 150
    assert here.info()["noticed_after_ms"] >= 150


def test_approvals_denials_and_rule_changes_are_in_the_control_log(settings):
    """A denial or a rule change leaves no run trace: the hash-chained control log has it,
    with who decided."""
    from decimal import Decimal

    from hearth.policy.rules import AutoLimits, RuleStore

    svc = Services.build(settings)
    rules = RuleStore(
        svc.conn, settings.approval_secret, Decimal("250"), AutoLimits(), on_change=svc.log_rule
    )
    rule = rules.create("bank_pay_bill", "larkfield-mobile", Decimal("40"), by="human:cli")
    rules.revoke(rule.id, by="human:cli")
    yes = svc.approvals.request("run_1", "bank_pay_bill", {"amount": "21.60"}, "why", "pay A")
    no = svc.approvals.request("run_1", "bank_pay_bill", {"amount": "99.00"}, "why", "pay B")
    svc.approvals.approve(yes.id, by="human:dashboard")
    svc.approvals.deny(no.id, by="human:cli")
    records = [
        (r["type"], r["data"]["by"], r["data"].get("change") or r["data"].get("decision"))
        for r in svc.control.records()
    ]
    assert records == [
        ("rule_changed", "human:cli", "created"),
        ("rule_changed", "human:cli", "revoked"),
        ("approval_decided", "human:dashboard", "approved"),
        ("approval_decided", "human:cli", "denied"),
    ]
    assert svc.verify_trace(control_path(settings)).ok


def test_reset_is_refused_while_another_hearth_is_running(settings):
    """The dashboard keeps its database open: a reset under it would leave it working on
    deleted state. Once it has stopped, the reset goes ahead."""
    from hearth.runtime import liveness

    dashboard = Services.build(settings)
    liveness.register(dashboard.conn, dashboard.process_id, "runtime")
    with pytest.raises(SetupNeeded, match="running in another process"):
        reset_state(settings)
    liveness.stopped(dashboard.conn, dashboard.process_id)
    dashboard.conn.close()
    assert "data/" in reset_state(settings)


@pytest.mark.parametrize("how", ["deleted", "cut short"])
def test_deleting_the_kill_file_and_the_control_log_is_not_a_resume(settings, how):
    """`rm KILL control.jsonl` while nothing runs: Hearth's database remembers the log, so
    the next Hearth stops, puts the KILL file back and says why; doctor and reset agree.
    Only a person's resume, with a reason, carries on."""
    svc = Services.build(settings)
    svc.stop("first", by="human:test")
    svc.resume("fine", by="human:test")
    svc.stop("going on holiday", by="human:test")
    svc.close()
    log = control_path(settings)
    lines = log.read_text(encoding="utf-8").splitlines(keepends=True)
    (settings.home / "KILL").unlink()
    if how == "deleted":
        log.unlink()
    else:
        log.write_text("".join(lines[:-1]), encoding="utf-8")  # the kill cut off the end
    with pytest.raises(SetupNeeded, match="kill switch"):
        reset_state(settings)

    again = Services.build(settings)
    assert again.kill.engaged() and (settings.home / "KILL").exists()
    last = again.control.records()[-1]
    assert last["type"] == "control_log_missing" and last["data"]["recorded_records"] == 3
    assert again.verify_trace(log).ok
    again.resume("I deleted it by mistake", by="human:test")
    assert not again.kill.engaged()
    again.close()


def test_a_running_hearth_stays_stopped_when_both_are_deleted(settings):
    svc = Services.build(settings)
    svc.stop("checking", by="human:test")
    (settings.home / "KILL").unlink()
    control_path(settings).unlink()
    assert svc.kill.engaged(), "still stopped"
    assert (settings.home / "KILL").exists(), "and the KILL file is back"
    assert [r["type"] for r in svc.control.records()] == ["control_log_missing"]
    svc.close()
