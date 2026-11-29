"""The signed manifest of the committed trails (audit/manifest.py). A trail rewritten with
fresh hashes still has a chain that holds; it no longer has the length and last hash the
manifest signed, and the manifest cannot be re-signed without the private key."""

import json
import shutil

import pytest

from hearth.audit import manifest as m
from hearth.audit.chain import AuditWriter, verify_file
from hearth.runtime.services import Services

from .conftest import REPO
from .test_audit_forgery import _rehash

TRAIL = next((REPO / "tests" / "evidence" / "04-standing-rule").glob("run_*.jsonl"))


def test_the_committed_trails_match_the_signed_manifest():
    result = m.check_all(REPO)
    assert result.errors == []
    assert result.checked == len(m.load(REPO).trails) >= 200
    # The public key is published in the README, so a swapped key shows in a diff.
    key = (REPO / m.PUBLIC_KEY_FILE).read_text(encoding="utf-8").strip()
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    assert key in readme and result.fingerprint in readme


@pytest.fixture
def repo(tmp_path):
    """A small repository: one committed trail, signed with a fresh key."""
    root = tmp_path / "repo"
    (root / "traces").mkdir(parents=True)
    shutil.copy(TRAIL, root / "traces" / TRAIL.name)
    m.sign(root, key_path=tmp_path / "private" / "signing.key", new_key=True)
    return root, root / "traces" / TRAIL.name


def _forge(trail):
    lines = trail.read_text(encoding="utf-8").splitlines()
    first = json.loads(lines[0])
    first["data"]["doc_path"] = "inbox/something-else.txt"
    lines[0] = json.dumps(first)
    trail.write_text("\n".join(_rehash(lines)) + "\n", encoding="utf-8")


def test_a_trail_rewritten_with_fresh_hashes_is_caught(repo):
    root, trail = repo
    assert m.check_all(root).errors == []
    _forge(trail)
    assert verify_file(trail, require_end=True).ok, "its chain and ending still hold"
    [(name, why)] = m.check_all(root).errors
    assert name == f"traces/{TRAIL.name}" and "rewritten" in why


def test_a_trail_cut_short_and_rehashed_is_caught(repo):
    root, trail = repo
    lines = trail.read_text(encoding="utf-8").splitlines()
    kept = [json.loads(x) for x in lines[:-3] + lines[-1:]]
    for i, rec in enumerate(kept, start=1):
        rec["seq"] = i  # renumbered, so the chain holds
    trail.write_text("\n".join(_rehash([json.dumps(r) for r in kept])) + "\n", encoding="utf-8")
    assert verify_file(trail, require_end=True).ok
    [(_, why)] = m.check_all(root).errors
    assert "events" in why


def test_an_edited_manifest_fails_its_signature(repo):
    root, trail = repo
    _forge(trail)
    manifest = json.loads((root / m.MANIFEST_FILE).read_text(encoding="utf-8"))
    entry = manifest["trails"][f"traces/{TRAIL.name}"]
    entry["head"] = verify_file(trail).last_hash  # the forger updates the manifest too
    (root / m.MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")
    [(_, why)] = m.check_all(root).errors
    assert "signature does not match" in why


def test_a_manifest_signed_with_another_key_is_refused(repo, tmp_path):
    root, trail = repo
    published = (root / m.PUBLIC_KEY_FILE).read_text(encoding="utf-8")
    _forge(trail)
    m.sign(root, key_path=tmp_path / "forger.key", new_key=True)  # a new key, a new manifest
    assert m.check_all(root).errors == [], "self-consistent, so only the published key tells"
    (root / m.PUBLIC_KEY_FILE).write_text(published, encoding="utf-8")
    [(_, why)] = m.check_all(root).errors
    assert "signed with another key" in why


def test_an_added_or_deleted_trail_is_caught(repo):
    root, trail = repo
    shutil.copy(trail, root / "traces" / "run_20990101T000000_added.jsonl")
    assert [w for _, w in m.check_all(root).errors] == ["not in the signed manifest"]
    (root / "traces" / "run_20990101T000000_added.jsonl").unlink()
    trail.unlink()
    assert [w for _, w in m.check_all(root).errors] == [
        "in the signed manifest, but the file is gone"
    ]


def test_a_deleted_manifest_is_caught(repo):
    root, _ = repo
    (root / m.MANIFEST_FILE).unlink()
    [(_, why)] = m.check_all(root).errors
    assert "missing" in why


def test_audit_verify_checks_committed_trails_against_the_manifest(settings):
    """`hearth audit verify` on a clone: committed trails are made elsewhere (no seal to
    check), so the signed manifest is what catches a rewrite. This Hearth's own new runs
    are not in the manifest yet, and that is fine."""
    settings.traces_dir.mkdir(parents=True, exist_ok=True)
    committed = settings.traces_dir / TRAIL.name
    shutil.copy(TRAIL, committed)
    m.sign(settings.home, key_path=settings.home / "private" / "signing.key", new_key=True)
    svc = Services.build(settings)
    r = svc.verify_trace(committed)
    assert r.ok and r.signed

    ctx = svc.start_run(scope=["read"], doc_path="inbox/bill.txt", kind="text")
    ctx.finish("done", "ok")
    mine = svc.verify_trace(ctx.trace_path)
    assert mine.ok and mine.seal == "verified" and not mine.signed

    other = AuditWriter(settings.traces_dir / "run_20990101T000000_abcdef.jsonl")
    other.append(
        {"ts": "2099-01-01T00:00:00Z", "run_id": "r", "type": "run_finished", "actor": "code"}
    )
    assert svc.verify_trace(other.path).error == (
        "not written by this Hearth (no seals) and not a committed, signed trail"
    )

    _forge(committed)
    r = svc.verify_trace(committed)
    assert not r.ok and "rewritten" in r.error


def test_only_trails_in_the_repository_count(repo):
    """Your own runs land in traces/ too: they are not part of the repository until you
    add them, so they don't make the check fail (running the demo keeps the tests green)."""
    import subprocess

    root, trail = repo

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-q")
    git("add", "traces")
    shutil.copy(trail, root / "traces" / "run_20990101T000000_mine.jsonl")
    result = m.check_all(root)
    assert result.errors == [] and result.not_committed == 1 and result.checked == 1
    git("add", "traces")  # added to the repository, but not signed
    assert [w for _, w in m.check_all(root).errors] == ["not in the signed manifest"]
