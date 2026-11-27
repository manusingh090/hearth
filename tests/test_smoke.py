import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hearth.cli import app
from hearth.config import load_settings

REPO = Path(__file__).resolve().parents[1]
HEARTH_VARS = [
    "ANTHROPIC_API_KEY",
    "HEARTH_HOME",
    "HEARTH_LLM_MODE",
    "HEARTH_MODEL_PLANNER",
    "HEARTH_MODEL_EXTRACTOR",
    "HEARTH_PLANNER_EFFORT",
    "HEARTH_EXTRACTOR_EFFORT",
    "HEARTH_APPROVAL_SECRET",
    "HEARTH_DASHBOARD_PORT",
    "HEARTH_SANDBOX_PORT",
    "HEARTH_FAULTS",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in HEARTH_VARS:
        monkeypatch.delenv(name, raising=False)


def test_help_lists_core_commands():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    for command in ("init", "doctor", "demo", "kill", "approve", "traps", "audit"):
        assert command in result.output


def test_defaults(tmp_path):
    s = load_settings(tmp_path)
    assert s.llm_mode == "live"
    assert s.model_planner == "claude-opus-5-5"
    assert s.planner_effort == "high"
    assert s.dashboard_port == 8787
    assert s.faults == frozenset()


def test_secrets_stay_out_of_repr(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setenv("HEARTH_APPROVAL_SECRET", "test-secret-not-real")
    text = repr(load_settings(tmp_path))
    assert "test-key-not-real" not in text
    assert "test-secret-not-real" not in text


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HEARTH_LLM_MODE", "yolo"),
        ("HEARTH_PLANNER_EFFORT", "huge"),
        ("HEARTH_SANDBOX_PORT", "99999"),
    ],
)
def test_bad_settings_are_rejected(tmp_path, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        load_settings(tmp_path)


def test_init_creates_env_with_secret(tmp_path, monkeypatch):
    shutil.copyfile(REPO / ".env.example", tmp_path / ".env.example")
    monkeypatch.setenv("HEARTH_HOME", str(tmp_path))
    result = CliRunner().invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    secrets = [
        line.split("=", 1)[1]
        for line in env_text.splitlines()
        if line.startswith("HEARTH_APPROVAL_SECRET=")
    ]
    assert len(secrets) == 1 and len(secrets[0]) >= 32


def test_unbuilt_commands_exit_2():
    result = CliRunner().invoke(app, ["kill"])
    assert result.exit_code == 2
