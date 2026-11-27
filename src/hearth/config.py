"""Settings, read from the environment and from .env in the Hearth home folder.

Secrets are kept out of reprs so they can never end up in a trace or a log line.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

LLM_MODES = frozenset({"live", "replay"})
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})


@dataclass(frozen=True)
class Settings:
    home: Path
    llm_mode: str
    model_planner: str
    model_extractor: str
    planner_effort: str
    extractor_effort: str
    dashboard_port: int
    sandbox_port: int
    faults: frozenset[str]
    anthropic_api_key: str | None = field(default=None, repr=False)
    approval_secret: str | None = field(default=None, repr=False)

    @property
    def inbox_dir(self) -> Path:
        return self.home / "inbox"

    @property
    def out_dir(self) -> Path:
        return self.home / "out"

    @property
    def traces_dir(self) -> Path:
        return self.home / "traces"

    @property
    def config_dir(self) -> Path:
        return self.home / "config"

    @property
    def trap_pack_dir(self) -> Path:
        return self.home / "agentware-trap-pack"


def resolve_home(home: Path | None = None) -> Path:
    """The Hearth home folder: an explicit path, else $HEARTH_HOME, else the current folder."""
    if home is not None:
        return Path(home).resolve()
    return Path(os.environ.get("HEARTH_HOME") or Path.cwd()).resolve()


def _choice(name: str, default: str, allowed: frozenset[str]) -> str:
    value = (os.environ.get(name) or default).strip().lower()
    if value not in allowed:
        raise ValueError(f"{name}={value!r} is not one of {sorted(allowed)}")
    return value


def _port(name: str, default: int) -> int:
    raw = os.environ.get(name) or str(default)
    try:
        port = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name}={raw!r} is not a port number") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{name}={port} is out of range")
    return port


def load_settings(home: Path | None = None) -> Settings:
    root = resolve_home(home)
    load_dotenv(root / ".env", override=False)
    env = os.environ.get
    faults = frozenset(f.strip() for f in (env("HEARTH_FAULTS") or "").split(",") if f.strip())
    return Settings(
        home=root,
        llm_mode=_choice("HEARTH_LLM_MODE", "live", LLM_MODES),
        model_planner=env("HEARTH_MODEL_PLANNER") or "claude-opus-5-5",
        model_extractor=env("HEARTH_MODEL_EXTRACTOR") or "claude-opus-5-5",
        planner_effort=_choice("HEARTH_PLANNER_EFFORT", "high", EFFORTS),
        extractor_effort=_choice("HEARTH_EXTRACTOR_EFFORT", "low", EFFORTS),
        dashboard_port=_port("HEARTH_DASHBOARD_PORT", 8787),
        sandbox_port=_port("HEARTH_SANDBOX_PORT", 8801),
        faults=faults,
        anthropic_api_key=env("ANTHROPIC_API_KEY") or None,
        approval_secret=env("HEARTH_APPROVAL_SECRET") or None,
    )
