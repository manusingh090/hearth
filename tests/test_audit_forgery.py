"""The audit trail against someone who edits the files: cutting a trail short, or
rewriting it with freshly computed hashes, is caught (the judge's two attacks)."""

import json

import pytest

from hearth.audit.chain import AuditWriter, _hash_record, verify_file
from hearth.jsonutil import canonical_json
from hearth.runtime.services import Services

from .conftest import REPO


@pytest.fixture
def svc(home, monkeypatch, settings):
    return Services.build(settings)


def _finished_run(svc, events=6):
    ctx = svc.start_run(scope=["read"], doc_path="inbox/bill.txt", kind="text")
    for i in range(events):
        ctx.emit("note", n=i)
    ctx.finish("done", "ok")
    return ctx


def _rehash(lines):
    """What a forger does: rewrite events and recompute every hash so the chain holds."""
    out, prev = [], "0" * 64
    for line in lines:
        rec = json.loads(line)
        rec.pop("mac", None)
        rec.pop("hash")
        rec["prev_hash"] = prev
        rec["hash"] = prev = _hash_record(rec)
        out.append(canonical_json(rec))
    return out


def test_an_untouched_trail_is_sealed_anchored_and_ended(svc):
    ctx = _finished_run(svc)
    r = svc.verify_trace(ctx.trace_path)
    assert r.ok and r.seal == "verified" and r.anchored and r.last_type == "run_finished"


def test_a_trail_cut_short_is_caught(svc):
    ctx = _finished_run(svc)
    lines = ctx.trace_path.read_text(encoding="utf-8").splitlines()
    ctx.trace_path.write_text("\n".join(lines[:5]) + "\n", encoding="utf-8")
    r = svc.verify_trace(ctx.trace_path)
    assert not r.ok and "cut short" in r.error
    # Even with no database to compare with, a finished run must end with run_finished.
    alone = verify_file(ctx.trace_path, require_end=True)
    assert not alone.ok and "not run_finished" in alone.error


def test_a_trail_rewritten_with_new_hashes_is_caught(svc):
    ctx = _finished_run(svc)
    lines = ctx.trace_path.read_text(encoding="utf-8").splitlines()
    forged = [line.replace('"n":3', '"n":99') for line in lines]
    ctx.trace_path.write_text("\n".join(_rehash(forged)) + "\n", encoding="utf-8")
    assert verify_file(ctx.trace_path).ok, "the plain hash chain alone would be fooled"
    r = svc.verify_trace(ctx.trace_path)
    assert not r.ok, "but not the database anchor"
    assert "last event differs" in r.error or "seal" in r.error


def test_a_resealed_trail_needs_the_secret(svc):
    """Rewrite and re-seal with a guessed key: the seal check fails line by line."""
    ctx = _finished_run(svc)
    lines = ctx.trace_path.read_text(encoding="utf-8").splitlines()
    ctx.trace_path.unlink()
    forger = AuditWriter(ctx.trace_path, key=b"not-the-household-secret")
    for line in lines:
        rec = json.loads(line)
        for k in ("mac", "hash", "seq", "prev_hash", "v"):
            rec.pop(k)
        forger.append(rec)
    r = svc.verify_trace(ctx.trace_path)
    assert not r.ok and "seal broken" in r.error


def test_a_sealed_trail_missing_from_the_database_is_not_trusted(svc):
    ctx = _finished_run(svc)
    svc.conn.execute("DELETE FROM audit_heads WHERE name = ?", (ctx.trace_path.name,))
    r = svc.verify_trace(ctx.trace_path)
    assert not r.ok and "missing from its database" in r.error


def test_a_running_trail_need_not_end_yet(svc):
    ctx = svc.start_run(scope=["read"], doc_path="inbox/x", kind="text")
    ctx.emit("note", n=1)
    assert svc.verify_trace(ctx.trace_path).ok


def test_trails_made_elsewhere_say_what_could_be_checked(svc):
    path = next((REPO / "tests" / "evidence" / "04-standing-rule").glob("*.jsonl"))
    r = svc.verify_trace(path)
    assert r.ok and r.seal in ("unsealed", "not checked") and not r.anchored


def test_the_control_log_is_sealed_and_anchored_too(svc):
    svc.stop("checking", by="human:test")
    svc.resume("fine", by="human:test")
    r = svc.verify_trace(svc.control.path)
    assert r.ok and r.seal == "verified" and r.anchored


def test_a_log_from_another_clone_in_traces_is_checked_as_made_elsewhere(svc):
    """Committed run logs in traces/ were sealed by another Hearth's secret: on this
    machine they get their chain and ending checked, and the signed manifest vouches for
    them. The same file, not committed and signed, is not this Hearth's: it fails."""
    import subprocess

    from hearth.audit import manifest

    other = AuditWriter(
        svc.settings.traces_dir / "run_20261129T000000_abcdef.jsonl",
        key=b"another-clones-secret-key",
    )
    other.append(
        {
            "ts": "2026-11-29T00:00:00Z",
            "run_id": "run_x",
            "type": "run_started",
            "actor": "code",
            "data": {},
        }
    )
    other.append(
        {
            "ts": "2026-11-29T00:00:01Z",
            "run_id": "run_x",
            "type": "run_finished",
            "actor": "code",
            "data": {"status": "done"},
        }
    )
    r = svc.verify_trace(other.path)
    assert not r.ok and "not a committed, signed trail" in r.error

    home = svc.settings.home
    subprocess.run(["git", "-C", str(home), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(home), "add", "traces"], check=True)
    manifest.sign(home, key_path=home / "private" / "signing.key", new_key=True)
    r = svc.verify_trace(other.path)
    assert r.ok and r.seal == "not checked" and r.signed and not r.anchored


def test_a_forged_trail_with_junk_seals_is_caught(svc):
    """Fresh hashes and made-up seals: the chain holds, but the seals are not this
    Hearth's, and the trail is not a committed, signed one."""
    forged = AuditWriter(
        svc.settings.traces_dir / "run_20261129T000000_0f0f0f.jsonl", key=b"made-up"
    )
    for t in ("run_started", "run_finished"):
        forged.append({"ts": "2026-11-29T00:00:00Z", "run_id": "r", "type": t, "actor": "code"})
    r = svc.verify_trace(forged.path)
    assert not r.ok and "seal broken" in r.error


def test_a_deleted_trail_is_reported(svc, home, monkeypatch):
    from typer.testing import CliRunner

    from hearth.cli import app

    from .conftest import TEST_SECRET

    monkeypatch.setenv("HEARTH_HOME", str(home))
    monkeypatch.setenv("HEARTH_APPROVAL_SECRET", TEST_SECRET)
    monkeypatch.setenv("HEARTH_LLM_MODE", "replay")
    ctx = _finished_run(svc)
    ctx.trace_path.unlink()
    assert svc.missing_trails() == [(ctx.trace_path.name, 8)]
    result = CliRunner().invoke(app, ["audit", "verify"])
    assert result.exit_code == 1 and "deleted" in result.output


def test_traces_still_verify_fully_after_a_reset(home, monkeypatch, settings):
    """The practice run DEMO.md asks for, then hearth reset --yes: the kept traces must
    still verify (the reset keeps each trail's record), and the reset is refused while the
    kill switch is engaged."""
    import pytest as _pt

    from hearth.app import SetupNeeded, reset_state

    svc = Services.build(settings)
    ctx = _finished_run(svc)
    svc.conn.close()
    reset_state(settings)
    after = Services.build(settings)
    r = after.verify_trace(ctx.trace_path)
    assert r.ok and r.anchored and r.seal == "verified", r.error
    after.stop("checking", by="human:test")
    with _pt.raises(SetupNeeded, match="resume it with a reason"):
        reset_state(settings)


def test_an_unsealed_trail_this_hearth_never_wrote_is_caught(svc):
    """A forged trail with no seals, placed in Hearth's own traces folder, that its
    database never heard of: the chain holds, but Hearth did not write it."""
    forged = AuditWriter(svc.settings.traces_dir / "run_20261129T000000_f0f0f0.jsonl")
    for t in ("run_started", "run_finished"):
        forged.append({"ts": "2026-11-29T00:00:00Z", "run_id": "r", "type": t, "actor": "code"})
    r = svc.verify_trace(forged.path)
    assert not r.ok and "not written by this Hearth" in r.error
