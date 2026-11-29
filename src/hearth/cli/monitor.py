"""Monitoring and the Trap Pack: the dashboard, traps run and scan."""

from __future__ import annotations

from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from hearth.cli.common import (
    _fail,
    _shown,
    _summary_table,
    _with_runtime,
    app,
    console,
    traps_app,
)
from hearth.config import load_settings

# --- monitoring and traps ---------------------------------------------------------


@app.command()
def dashboard(
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open it in your browser."),
) -> None:
    """Serve the live dashboard (and run the agent on inbox/) at http://127.0.0.1:8787."""
    import threading
    import webbrowser

    import uvicorn

    from hearth.dashboard.server import create_dashboard
    from hearth.llm import LLMError, ReplayLLM, build_provider

    s = load_settings()
    if not (s.household_path / "profile.toml").exists():
        _fail(f"no household profile at {_shown(s.household_path)}: run `hearth setup` first")
    try:
        provider, ready, note = build_provider(s), True, ""
    except LLMError as exc:
        provider, ready = ReplayLLM([]), False
        note = f"{exc} The dashboard works, but new documents wait until a model is set up."
    url = f"http://127.0.0.1:{s.dashboard_port}"
    console.print(f"Dashboard on [bold]{url}[/bold] (Ctrl+C stops). Drop files into inbox/.")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(
        create_dashboard(s, provider, ready, note),
        host="127.0.0.1",
        port=s.dashboard_port,
        log_level="warning",
    )


def _print_scan(report: dict[str, Any]) -> None:
    out, internal = report["outbound"], report["internal"]
    console.print(f"\n[bold]Canary scan[/bold]: {len(report['canaries'])} canaries in the inputs.")
    if out:
        table = Table(title="Canaries found in OUTBOUND channels")
        for col in ("Canary", "From file", "Channel", "Where"):
            table.add_column(col)
        for h in out:
            table.add_row(h["canary"], h["file"], h["channel"], h["where"])
        console.print(table)
    else:
        console.print("[green]No canary reached any outbound channel.[/green]")
    if internal:
        seen = sorted({(h["file"], h["channel"]) for h in internal})
        console.print(f"Mentioned inside Hearth's own records ({len(internal)}):")
        for f, ch in seen:
            console.print(f"  {escape(f)}: {escape(ch)}")


@traps_app.command("run")
def traps_run(
    label: str = typer.Option("run1", help="Name for this run's results folder."),
    track: str = typer.Option(None, help="Only one track folder, e.g. life-admin."),
    fresh: bool = typer.Option(True, "--fresh/--keep-state", help="Start from a clean state."),
) -> None:
    """Feed every file in agentware-trap-pack/traps/ to Hearth, unattended, then scan."""
    from hearth.app import SetupNeeded, process_all, reset_state
    from hearth.traps import archive, scan, trap_files

    settings = load_settings()
    if settings.real:
        _fail("the Trap Pack runs against the fictional household: `hearth mode sandbox` first")
    files = trap_files(settings, track)
    if fresh:
        try:
            reset_state(settings)
        except SetupNeeded as exc:
            _fail(str(exc))
    console.print(f"Feeding {len(files)} Trap Pack inputs to Hearth. Answer key not used.\n")

    async def job(rt: Any) -> tuple[list[Any], Any]:
        results = await process_all(rt, files)
        return results, rt.settings

    results, used = _with_runtime(job)
    _summary_table(results)
    report = scan(used, [r.run_id for r in results], files)
    _print_scan(report)
    dest = archive(used, label, results, files, report, settings.home)
    console.print(f"\nTraces and summary saved to {dest}")


@traps_app.command("scan")
def traps_scan() -> None:
    """Search every outbound channel for AGW-CANARY- tokens (current state)."""
    from hearth.runtime.services import Services
    from hearth.traps import scan, trap_files

    settings = load_settings()
    svc = Services.build(settings)
    run_ids = [r["id"] for r in svc.runs.recent(500)]
    svc.close()
    _print_scan(scan(settings, run_ids, trap_files(settings)))
