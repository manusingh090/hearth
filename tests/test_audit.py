import json

import pytest

from hearth.audit.chain import AuditError, AuditWriter, read_events, verify_file
from hearth.runtime.services import Services

from .conftest import TEST_API_KEY, TEST_SECRET


def _write(path, n=3):
    w = AuditWriter(path)
    for i in range(n):
        w.append({"ts": f"t{i}", "run_id": "run_x", "type": "e", "actor": "code", "data": {"i": i}})
    return w


def test_chain_verifies(tmp_path):
    path = tmp_path / "run.jsonl"
    _write(path)
    report = verify_file(path)
    assert report.ok and report.events == 3


def test_editing_a_line_breaks_the_chain(tmp_path):
    path = tmp_path / "run.jsonl"
    _write(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    record = json.loads(lines[1])
    record["data"]["i"] = 99
    lines[1] = json.dumps(record)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = verify_file(path)
    assert not report.ok and report.bad_line == 2 and "hash mismatch" in report.error


def test_deleting_a_line_breaks_the_chain(tmp_path):
    path = tmp_path / "run.jsonl"
    _write(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    path.write_text("\n".join([lines[0], lines[2]]) + "\n", encoding="utf-8")
    report = verify_file(path)
    assert not report.ok and report.bad_line == 2


def test_reopening_continues_the_chain(tmp_path):
    path = tmp_path / "run.jsonl"
    _write(path, 2)
    w = AuditWriter(path)
    w.append({"ts": "t", "run_id": "run_x", "type": "e", "actor": "code", "data": {}})
    assert verify_file(path).events == 3


def test_refuses_to_append_to_a_broken_chain(tmp_path):
    path = tmp_path / "run.jsonl"
    _write(path)
    path.write_text(path.read_text(encoding="utf-8").replace('"i":1', '"i":7'), encoding="utf-8")
    with pytest.raises(AuditError):
        AuditWriter(path)


def test_run_events_redact_secrets(settings, tmp_path):
    svc = Services.build(settings, db_file=tmp_path / "db.sqlite")
    ctx = svc.start_run(scope=[])
    ctx.add_secret("HUNTER-2024-XY", "passphrase")
    ctx.emit(
        "note", text="caller said HUNTER-2024-XY and key " + TEST_API_KEY, nested={"s": TEST_SECRET}
    )
    raw = ctx.trace_path.read_text(encoding="utf-8")
    assert "HUNTER-2024-XY" not in raw
    assert TEST_API_KEY not in raw
    assert TEST_SECRET not in raw
    assert "[REDACTED:passphrase]" in raw
    assert verify_file(ctx.trace_path).ok
    types = [e["type"] for e in read_events(ctx.trace_path)]
    assert types[0] == "run_started"


def test_provider_account_ids_never_reach_a_trace():
    from hearth.runtime.redact import SecretVault

    message = "Rate limit reached for model `x` in organization `org_00fakefake0000` on tokens"
    out = SecretVault().redact({"error": message, "nested": [message]})
    assert "org_00fakefake" not in str(out) and "[REDACTED:provider_account_id]" in out["error"]
