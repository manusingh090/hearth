"""Wiring for the CLI and the dashboard: settings -> provider -> services -> agent -> sandbox."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from hearth.agent.runner import Hearth, RunSummary
from hearth.config import Settings, load_settings, with_fresh_mail
from hearth.connectors.mail import FetchReport, Mailbox
from hearth.llm import Provider, build_provider, pick_model
from hearth.runtime import db, liveness
from hearth.runtime.control import ControlLog, control_path, missing
from hearth.runtime.services import AUDIT_HEADS, Services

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
        available = await provider.list_models()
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
    mailserver: object | None = None
    beat_task: object | None = None

    def close(self) -> None:
        if self.beat_task is not None:
            self.beat_task.cancel()  # type: ignore[attr-defined]
        if self.services.process_id:
            liveness.stopped(self.services.conn, self.services.process_id)
        if self.mailserver is not None:
            self.mailserver.stop()  # type: ignore[attr-defined]
        if self.sandbox is not None:
            self.sandbox.stop()  # type: ignore[attr-defined]
        self.services.close()


async def open_runtime(
    settings: Settings | None = None, provider: Provider | None = None, start_sandbox: bool = True
) -> Runtime:
    from hearth_sandbox.portal import ensure_running

    settings = settings or load_settings()
    if not (settings.household_path / "profile.toml").exists():
        raise SetupNeeded(
            f"no household profile at {settings.household_path}; run `hearth setup` first"
            if settings.real
            else f"no household profile at {settings.household_path}"
        )
    provider = provider or build_provider(settings)
    settings = await resolve_models(settings, provider)
    services = Services.build(settings)
    # Real mode never starts the sandbox: there is nothing fake to talk to.
    try:
        sandbox = (
            ensure_running(settings.home, settings.sandbox_port, settings.faults)
            if start_sandbox and not settings.real
            else None
        )
    except RuntimeError as exc:
        services.conn.close()
        raise SetupNeeded(
            f"{exc}: another program is using port {settings.sandbox_port}. Stop it, or set"
            " HEARTH_SANDBOX_PORT to a free port"
        ) from exc
    mailserver = start_trial_mail(settings) if settings.trial else None
    runtime = Runtime(settings, services, Hearth(services, provider), sandbox, mailserver)
    # This process checks in while it runs, and closes the runs of one that died.
    liveness.register(services.conn, services.process_id or "", "runtime")
    runtime.beat_task = asyncio.create_task(_beat(services))
    sweep_interrupted(runtime)
    return runtime


async def _beat(services: Services) -> None:
    while True:
        await asyncio.sleep(liveness.BEAT_EVERY_S)
        liveness.beat(services.conn, services.process_id or "")


def sweep_interrupted(runtime: Runtime) -> list[dict[str, Any]]:
    """Runs left "running" by a Hearth process that died: mark them interrupted and say so
    in the brief. Their documents were never counted as handled, so they are done again."""
    swept = runtime.services.sweep()
    for run in swept:
        name = Path(run["doc_path"] or "").name or run["kind"] or run["run_id"]
        runtime.hearth.ledger.add_brief_item(
            run["run_id"],
            "watch",
            "warn",
            f"Interrupted: {name}",
            "Hearth was stopped (the computer or the process) in the middle of this. Nothing"
            " was finished for it; a document in inbox/ is handled again by itself (or run it"
            " again). An interrupted payment is checked with the bank at the next follow-up.",
        )
    if swept:
        log.info("closed %d run(s) left by a process that stopped", len(swept))
    return swept


def start_trial_mail(settings: Settings) -> object | None:
    """Trial mode: the local test mail server, loaded with the sample emails once."""
    from hearth_sandbox.mailserver import TestMailServer

    server = TestMailServer(
        settings.state_dir / "test-mail",
        settings.imap_port,
        settings.smtp_port,
        settings.imap_user or "",
        settings.imap_password or "",
    )
    marker = server.store.root / ".loaded"
    if not marker.exists():
        for eml in sorted((settings.fixtures_dir / "trial-mail").glob("*.eml")):
            server.store.add(eml.read_bytes(), eml.name, genuine=True)
        marker.write_text("sample emails loaded\n", encoding="utf-8")
    return server if server.start() else None


class SetupNeeded(RuntimeError):
    pass


def refresh_mail(runtime: Runtime) -> bool:
    """Real mode: if the mailbox was not set up at start-up, look in .env again.
    True when mail is ready to use now."""
    if not runtime.settings.real:
        return False
    if runtime.settings.mail_ready and runtime.hearth.mailer is not None:
        return True
    fresh = with_fresh_mail(runtime.settings)
    if fresh.mail_ready and (
        fresh.imap_password != runtime.settings.imap_password
        or fresh.imap_user != runtime.settings.imap_user
        or (fresh.smtp_ready and runtime.hearth.mailer is None)
    ):
        runtime.settings = fresh
        runtime.hearth.enable_mail(fresh)
        log.info("mail settings picked up from .env")
    return runtime.settings.mail_ready


async def check_mail(runtime: Runtime) -> FetchReport:
    """Read new mail (read-only) and save the bills and renewals into inbox/.
    Only real mode reads a real mailbox."""
    settings = runtime.settings
    if not settings.real:
        raise SetupNeeded("the mailbox is only read in real mode (HEARTH_MODE=real)")
    runtime.services.kill.check()  # stopped: nothing is read until a person resumes
    box = Mailbox(settings, runtime.hearth.household, settings.mail_state_path)
    return await asyncio.to_thread(box.fetch, settings.inbox_dir)


DOC_SUFFIXES = {".eml", ".html", ".htm", ".txt", ".csv", ".json", ".md", ".pdf", ".ics"}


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
    """Delete local runtime state (database, outputs, inbox copies). Traces are kept, and so
    is the database's record of every trail (each one's length and last hash), so the kept
    traces still verify fully afterwards. Refused while the kill switch is engaged: only a
    person resumes, with a reason, and a reset is not a way round that. Refused too while
    another Hearth process is running: it would carry on with the deleted state."""
    in_log = ControlLog(control_path(settings), settings.traces_dir).open_kill()
    gone = control_missing(settings)
    if (settings.home / "KILL").exists() or in_log is not None or gone:
        raise SetupNeeded(
            "the kill switch is engaged: resume it with a reason first"
            ' (hearth resume --reason "...")'
        )
    alive = _running(settings)
    if alive:
        pids = ", ".join(str(p["pid"]) for p in alive)
        raise SetupNeeded(
            f"Hearth is running in another process (pid {pids}): stop it first (the"
            " dashboard, `hearth watch`). It would go on using the old state. A process that"
            f" ended without saying so counts as running for {liveness.STALE_AFTER_S} s."
        )
    removed = []
    data = settings.state_dir / "data"
    heads = _audit_heads(settings)
    if data.exists():
        shutil.rmtree(data)
        removed.append("data/")
    if heads:
        conn = db.connect(db.db_path(settings.state_dir))
        conn.executescript(AUDIT_HEADS)
        conn.executemany(
            "INSERT OR REPLACE INTO audit_heads (name, events, head) VALUES (?, ?, ?)", heads
        )
        conn.close()
    if settings.out_dir.exists():
        shutil.rmtree(settings.out_dir)
        removed.append("out/")
    if settings.inbox_dir.exists():
        for p in settings.inbox_dir.iterdir():
            if p.is_file() and p.name != ".gitkeep":
                p.unlink()
        removed.append("inbox/ files")
    return removed


def control_missing(settings: Settings) -> str | None:
    """The control log was deleted or cut short since Hearth last wrote it (by the
    database's record of it): Hearth counts that as stopped."""
    path = control_path(settings)
    recorded = {name: (events, head) for name, events, head in _audit_heads(settings)}
    return missing(path, recorded.get(path.name))


def _running(settings: Settings) -> list[dict[str, Any]]:
    path = db.db_path(settings.state_dir)
    if not path.exists():
        return []
    conn = db.connect(path)
    try:
        return liveness.running(conn)
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _audit_heads(settings: Settings) -> list[tuple[str, int, str]]:
    path = db.db_path(settings.state_dir)
    if not path.exists():
        return []
    conn = db.connect(path)
    try:
        return [tuple(r) for r in conn.execute("SELECT name, events, head FROM audit_heads")]
    except sqlite3.OperationalError:  # a database from before trail records
        return []
    finally:
        conn.close()


FOLLOW_UP_EVERY_S = 3600
RETRY_CHECK_EVERY_S = 300


async def follow_up(runtime: Runtime, today: date | None = None) -> list[RunSummary]:
    """Act on whatever is due in the ledger: paid bills, chases, lapsed approvals."""
    sweep_interrupted(runtime)
    if runtime.services.kill.engaged():
        return []
    from hearth.agent.undo import send_due

    await send_due(runtime.hearth)
    retried = await runtime.hearth.retry_paused()
    return retried + await runtime.hearth.follow_up(today)


async def process_all(runtime: Runtime, paths: list[Path]) -> list[RunSummary]:
    results = []
    for path in paths:
        if runtime.services.kill.engaged():
            break
        results.append(await runtime.hearth.process(path))
    return results
