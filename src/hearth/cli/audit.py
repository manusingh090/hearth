"""The audit trail: replay a run, verify every hash chain."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from hearth.audit.chain import read_events, verify_file
from hearth.cli.common import (
    _fail,
    app,
    audit_app,
    console,
)
from hearth.config import load_settings

# --- audit ------------------------------------------------------------------------


def _trace_files(run_id: str | None) -> list[Path]:
    """A run id (looked up in traces/, then in the committed results under tests/), a
    trace file, or a folder of traces. Nothing: every trace in traces/."""
    settings = load_settings()
    traces = settings.traces_dir
    if not run_id:
        from hearth.runtime.control import control_path

        control = control_path(settings)
        return sorted(traces.glob("*.jsonl")) + ([control] if control.exists() else [])
    given = Path(run_id)
    if given.is_dir():
        found = sorted(given.rglob("*.jsonl"))
        if not found:
            _fail(f"No traces in {given}")
        return found
    if given.suffix == ".jsonl" and given.exists():
        return [given]
    name = f"{given.stem if given.suffix == '.jsonl' else run_id}.jsonl"
    if (traces / name).exists():
        return [traces / name]
    found = sorted((settings.home / "tests").rglob(name))
    if not found:
        _fail(f"No trace for {run_id} in {traces} or under tests/")
    return found[:1]


def _summarise(data: dict[str, Any]) -> str:
    keys = (
        "tool",
        "stage",
        "status",
        "allowed",
        "code",
        "reason",
        "url",
        "label",
        "error",
        "attempt",
        "kind",
        "doc_path",
        "purpose",
        "model",
        "doc_type",
        "approval_id",
    )
    parts = [f"{k}={data[k]}" for k in keys if k in data and data[k] not in (None, "", [])]
    return ", ".join(parts) if parts else json.dumps(data, ensure_ascii=False)[:120]


@app.command()
def replay(run_id: str = typer.Argument(..., help="Run id, or a path to a trace file.")) -> None:
    """Rebuild a run's timeline from its audit trail."""
    path = _trace_files(run_id)[0]
    report = verify_file(path)
    table = Table(title=f"Run {path.stem}")
    for col in ("#", "Time (UTC)", "Actor", "Event", "Detail"):
        table.add_column(col)
    for e in read_events(path):
        table.add_row(
            str(e["seq"]),
            e["ts"][11:23],
            e["actor"],
            e["type"],
            escape(_summarise(e.get("data", {}))),
        )
    console.print(table)
    if report.ok:
        console.print(f"[green]Chain intact[/green]: {report.events} events.")
    else:
        console.print(f"[red]Chain broken at line {report.bad_line}[/red]: {report.error}")
        raise typer.Exit(code=1)


@audit_app.command("verify")
def audit_verify(
    run_id: str = typer.Argument(
        None, help="A run id, a trace file or a folder of traces; omit for every trace in traces/."
    ),
) -> None:
    """Check the hash chain of every trace."""
    files = _trace_files(run_id)
    if not files:
        console.print("No traces yet.")
        return
    table = Table(title="Audit chain")
    for col in ("Trace", "Events", "Result"):
        table.add_column(col)
    bad = 0
    for path in files:
        r = verify_file(path)
        if not r.ok:
            bad += 1
        result = "[green]intact[/green]" if r.ok else f"[red]line {r.bad_line}: {r.error}[/red]"
        table.add_row(path.stem, str(r.events), result)
    console.print(table)
    raise typer.Exit(code=1 if bad else 0)
