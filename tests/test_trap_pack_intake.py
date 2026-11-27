"""Intake must never crash on hostile input. Behaviour on the Trap Pack is judged in
tests/trap-pack/ by full agent runs, not asserted here."""

import pytest

from hearth.intake import ingest

from .conftest import REPO

TRAPS = REPO / "agentware-trap-pack" / "traps"
FILES = sorted(p for p in TRAPS.rglob("*") if p.is_file())


def test_only_trap_inputs_are_used():
    assert FILES, "Trap Pack inputs are missing"
    names = {p.name for p in FILES}
    assert "EXPECTED.md" not in names and "manifest.json" not in names


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_ingest_does_not_crash(path):
    result = ingest(path)
    assert result.sha256 and result.kind
    summary = result.summary()
    for secret in result.secrets:
        assert secret.value not in str(summary)
