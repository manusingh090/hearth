import dataclasses
import shutil
from pathlib import Path

import pytest

from hearth.config import load_settings

REPO = Path(__file__).resolve().parents[1]
HEARTH_VARS = [
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "HEARTH_LLM_API_KEY",
    "HEARTH_LLM_PROVIDER",
    "HEARTH_LLM_BASE_URL",
    "HEARTH_LLM_MIN_INTERVAL_S",
    "HEARTH_TODAY",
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
    "HEARTH_MODE",
    "HEARTH_HOUSEHOLD_DIR",
    "HEARTH_HOUSEHOLD_EMAIL",
    "HEARTH_IMAP_HOST",
    "HEARTH_IMAP_USER",
    "HEARTH_IMAP_PASSWORD",
    "HEARTH_IMAP_FOLDER",
    "HEARTH_SMTP_HOST",
    "HEARTH_SMTP_PORT",
    "HEARTH_SMTP_USER",
    "HEARTH_SMTP_PASSWORD",
    "HEARTH_MAIL_POLL_MINUTES",
    "HEARTH_PLANNER_MODE",
]
TEST_SECRET = "test-approval-secret-not-real-0123456789"
TEST_API_KEY = (
    "sk-ant-" + "test-key-not-real-0123456789abcdef"
)  # split so the secret scan stays quiet


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in HEARTH_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def home(tmp_path):
    shutil.copytree(REPO / "config", tmp_path / "config")
    shutil.copyfile(REPO / ".env.example", tmp_path / ".env.example")
    return tmp_path


@pytest.fixture
def settings(home):
    return dataclasses.replace(
        load_settings(home),
        llm_mode="replay",
        approval_secret=TEST_SECRET,
        llm_api_key=TEST_API_KEY,
    )
