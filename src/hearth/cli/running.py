"""Running Hearth: run, demo, watch, tick, mail, and the trial test mailbox."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from hearth.cli.common import (
    _fail,
    _summary_table,
    _with_runtime,
    app,
    console,
)
from hearth.config import load_settings
from hearth.runtime.killswitch import Killed

# --- running ----------------------------------------------------------------------


@app.command()
def run(paths: list[Path] = typer.Argument(..., exists=True, dir_okay=False)) -> None:
    """Process documents now, unattended, with a live log."""
    from hearth.app import follow_up, process_all

    async def job(rt: Any) -> list[Any]:
        return await process_all(rt, paths) + await follow_up(rt)

    _summary_table(_with_runtime(job))


@app.command()
def demo(
    fresh: bool = typer.Option(False, "--fresh", help="Clear local state first (not traces)."),
) -> None:
    """Drop the demo documents into inbox/ and handle them all, unattended."""
    from hearth.app import SetupNeeded, process_all, reset_state, stage_demo

    settings = load_settings()
    if settings.real:
        _fail("the demo uses the fictional household; it does not run in real mode")
    if fresh:
        try:
            removed = reset_state(settings)
        except SetupNeeded as exc:
            _fail(str(exc))
        console.print(f"Cleared: {', '.join(removed) or 'nothing'}")
    paths = stage_demo(settings)
    console.print(f"Dropped {len(paths)} documents into inbox/. Hands off the keyboard.")

    async def job(rt: Any) -> tuple[list[Any], list[Any]]:
        from hearth.app import follow_up

        results = await process_all(rt, paths) + await follow_up(rt)
        return results, rt.services.approvals.list("pending")

    results, pending = _with_runtime(job)
    _summary_table(results)
    if pending:
        console.print()
        console.print("[bold]Waiting for you[/bold] (approve with `hearth approve <id>`):")
        for a in pending:
            console.print(f"  {a.id}  {escape(a.display)}")
    console.print()
    console.print("Brief: out/brief.md  ·  `hearth brief` to read it")


@app.command()
def watch() -> None:
    """Handle everything in inbox/, then keep watching it for new documents (Ctrl+C stops)."""
    from watchfiles import Change, awatch

    from hearth.app import inbox_files, process_all

    async def poll_mail(rt: Any) -> None:
        from hearth.app import check_mail, refresh_mail

        waiting_said = stopped_said = False
        while True:
            if not refresh_mail(rt):
                if not waiting_said:
                    console.print("[dim]mailbox not set up yet: watching .env for it[/dim]")
                    waiting_said = True
                await asyncio.sleep(30)
                continue
            if rt.services.kill.engaged():  # stopped: read nothing until a person resumes
                if not stopped_said:
                    console.print("[red]kill switch engaged[/red]: not reading mail")
                    stopped_said = True
                await asyncio.sleep(5)
                continue
            stopped_said = False
            try:
                report = await check_mail(rt)
                if report.saved:
                    console.print(f"[cyan]mail[/cyan] {len(report.saved)} new bill(s) saved")
            except Killed:
                pass  # stopped by the kill switch; nothing is read until resume
            except Exception as exc:  # keep watching; say what went wrong
                console.print(f"[yellow]mail check failed[/yellow]: {escape(str(exc))}")
            await asyncio.sleep(rt.settings.mail_poll_minutes * 60)

    async def hourly(rt: Any) -> None:
        from hearth.app import FOLLOW_UP_EVERY_S, follow_up

        while True:
            await asyncio.sleep(FOLLOW_UP_EVERY_S)
            done = await follow_up(rt)
            if done:
                _summary_table(done)

    async def alerts(rt: Any) -> None:
        from hearth.agent.alerts import send_alerts

        while True:  # alerts go out even while stopped (agent/alerts.py)
            try:
                await send_alerts(rt.hearth)
            except Exception as exc:
                console.print(f"[yellow]could not send alerts[/yellow]: {escape(str(exc))}")
            await asyncio.sleep(10)

    async def job(rt: Any) -> None:
        from hearth.app import follow_up

        inbox = rt.settings.inbox_dir
        inbox.mkdir(parents=True, exist_ok=True)
        await process_all(rt, inbox_files(inbox))
        await follow_up(rt)
        follow_task = asyncio.create_task(hourly(rt))
        mail_task = None
        if rt.settings.real:
            mail_task = asyncio.create_task(poll_mail(rt))
            console.print(
                f"[dim]checking the mailbox every {rt.settings.mail_poll_minutes} min"
                " (read-only)[/dim]"
            )
        console.print(f"[dim]watching {inbox} ...[/dim]")
        alert_task = asyncio.create_task(alerts(rt))
        try:
            await _follow_inbox(rt, inbox)
        finally:
            alert_task.cancel()
            follow_task.cancel()
            if mail_task:
                mail_task.cancel()

    async def _follow_inbox(rt: Any, inbox: Path) -> None:
        async for changes in awatch(inbox):
            new = sorted({Path(p) for c, p in changes if c in (Change.added, Change.modified)})
            ready = [p for p in new if p.exists() and p in inbox_files(inbox)]
            if ready:
                from hearth.app import follow_up

                await process_all(rt, ready)
                await follow_up(rt)

    try:
        _with_runtime(job)
    except KeyboardInterrupt:
        console.print("stopped watching")


testmail_app = typer.Typer(
    help="Trial mode's local test mailbox: add an email, see what Hearth sent.",
    no_args_is_help=True,
)
app.add_typer(testmail_app, name="testmail")


def _trial_store() -> Any:
    from hearth_sandbox.mailserver import MailStore

    s = load_settings()
    if not s.trial:
        _fail("the test mailbox is for trial mode: run `hearth mode trial` first")
    return MailStore(s.state_dir / "test-mail")


@testmail_app.command("add")
def testmail_add(
    path: Path = typer.Argument(..., exists=True, dir_okay=False),
    genuine: bool = typer.Option(
        False,
        "--genuine",
        help="Stand in for an email a real mail server checked: DKIM and SPF pass for its"
        " From: domain. Without it, the email counts as unauthenticated.",
    ),
) -> None:
    """Deliver an .eml file to the test mailbox, as if it had just arrived. The test server
    stamps its own Authentication-Results, replacing any in the file that claim to be its."""
    uid = _trial_store().add(path.read_bytes(), path.name, genuine=genuine)
    how = "as genuine" if genuine else "as unauthenticated (add --genuine to pass DKIM/SPF)"
    console.print(f"Delivered {path.name} to the test mailbox (UID {uid}), {how}.")


@testmail_app.command("sent")
def testmail_sent() -> None:
    """List the emails Hearth sent through the test mail server."""
    import email
    from email.policy import default as default_policy

    store = _trial_store()
    files = sorted(store.sent.glob("*.eml"))
    if not files:
        console.print("Hearth has not sent anything yet.")
        return
    table = Table(title=f"Sent by Hearth ({store.sent})")
    for col in ("#", "To", "Subject", "Attachments"):
        table.add_column(col, overflow="fold")
    for f in files:
        msg = email.message_from_bytes(f.read_bytes(), policy=default_policy)
        names = [a.get_filename() or "?" for a in msg.iter_attachments()]
        table.add_row(f.stem, escape(str(msg["To"])), escape(str(msg["Subject"])), ", ".join(names))
    console.print(table)


@app.command()
def tick(
    as_of: str = typer.Option(
        None, "--as-of", help="Sandbox only: pretend today is this date (YYYY-MM-DD), for demos."
    ),
) -> None:
    """Follow up on everything open: paid bills, due dates, claims, renewals, approvals."""
    import os
    from datetime import date

    from hearth.app import follow_up

    day = None
    if as_of:
        if load_settings().real:
            _fail("--as-of is for the sandbox; real mode always uses the real date")
        try:
            day = date.fromisoformat(as_of)
        except ValueError:
            _fail(f"--as-of {as_of!r} is not a YYYY-MM-DD date")
        os.environ["HEARTH_TODAY"] = day.isoformat()

    results = _with_runtime(lambda rt: follow_up(rt, day))
    if not results:
        console.print("Nothing is due. Hearth checked bills, claims, renewals and approvals.")
        return
    _summary_table(results)


@app.command()
def mail(
    process: bool = typer.Option(True, "--process/--no-process", help="Handle what is saved."),
) -> None:
    """Real mode: read your mailbox (read-only) and handle new bills and renewals."""
    from hearth.app import check_mail, process_all

    async def job(rt: Any) -> Any:
        report = await check_mail(rt)
        console.print(
            f"Checked {report.checked} new email(s): saved {len(report.saved)} that look like"
            f" bills or renewals, left {report.skipped} private ones unread."
        )
        if process and report.saved:
            return await process_all(rt, report.saved)
        return []

    results = _with_runtime(job)
    if results:
        _summary_table(results)
