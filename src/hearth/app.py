"""Wiring for the CLI and the dashboard: settings -> provider -> services -> agent -> sandbox."""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from hearth.agent.runner import Hearth, RunSummary
from hearth.config import Settings, load_settings
from hearth.llm import Provider, build_provider, pick_model
from hearth.runtime.services import Services

log = logging.getLogger(__name__)


async def resolve_models(settings: Settings, provider: Provider) -> Settings:
    """Use the configured models if the provider offers them, else the closest current ones.
    Free-tier model line-ups change; this keeps a fresh clone working."""
    if (
        settings.llm_mode != "live"
        or settings.models_pinned
        or not hasattr(provider, "list_models")
    ):
        return settings
    try:
        available = await provider.list_models()  # type: ignore[attr-defined]
    except Exception as exc:
        log.warning("could not list models (%s); using %s", exc, settings.model_planner)
        return settings
    hint = settings.preset.model_hint
    planner = pick_model(available, settings.model_planner, hint) or settings.model_planner
    extractor = pick_model(available, settings.model_extractor, hint) or planner
    return replace(settings, model_planner=planner, model_extractor=extractor)


@dataclass
class Runtime:
    settings: Settings
    services: Services
    hearth: Hearth
    sandbox: object | None

    def close(self) -> None:
        if self.sandbox is not None:
            self.sandbox.stop()  # type: ignore[attr-defined]
        self.services.close()


async def open_runtime(
    settings: Settings | None = None, provider: Provider | None = None, start_sandbox: bool = True
) -> Runtime:
    from hearth_sandbox.portal import ensure_running

    settings = settings or load_settings()
    provider = provider or build_provider(settings)
    settings = await resolve_models(settings, provider)
    services = Services.build(settings)
    sandbox = (
        ensure_running(settings.home, settings.sandbox_port, settings.faults)
        if start_sandbox
        else None
    )
    return Runtime(settings, services, Hearth(services, provider), sandbox)


DOC_SUFFIXES = {".eml", ".html", ".htm", ".txt", ".csv", ".json", ".md"}


def inbox_files(folder: Path) -> list[Path]:
    return sorted(
        p
        for p in folder.iterdir()
        if p.is_file()
        and p.suffix.lower() in DOC_SUFFIXES
        and p.name != "README.md"
        and not p.name.startswith(".")
    )


def stage_demo(settings: Settings) -> list[Path]:
    """Copy the demo documents into inbox/ and return them in order."""
    source = settings.fixtures_dir / "demo-inbox"
    settings.inbox_dir.mkdir(parents=True, exist_ok=True)
    staged = []
    for src in inbox_files(source):
        dst = settings.inbox_dir / src.name
        shutil.copyfile(src, dst)
        staged.append(dst)
    return staged


def reset_state(settings: Settings) -> list[str]:
    """Delete local runtime state (database, outputs, inbox copies). Traces are kept."""
    removed = []
    data = settings.home / "data"
    if data.exists():
        shutil.rmtree(data)
        removed.append("data/")
    if settings.out_dir.exists():
        shutil.rmtree(settings.out_dir)
        removed.append("out/")
    if settings.inbox_dir.exists():
        for p in settings.inbox_dir.iterdir():
            if p.is_file() and p.name != ".gitkeep":
                p.unlink()
        removed.append("inbox/ files")
    (settings.home / "KILL").unlink(missing_ok=True)
    return removed


async def process_all(runtime: Runtime, paths: list[Path]) -> list[RunSummary]:
    results = []
    for path in paths:
        if runtime.services.kill.engaged():
            break
        results.append(await runtime.hearth.process(path))
    return results
