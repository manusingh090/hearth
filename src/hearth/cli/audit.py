"""The audit trail: replay a run, verify every hash chain."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from hearth.audit.chain import VerifyReport, read_events
from hearth.cli.common import (
    _fail,
    _services,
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
    report = _services().verify_trace(path)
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
        console.print(f"[green]Intact[/green]: {report.events} events; {_how(report)}.")
    else:
        console.print(f"[red]Chain broken at line {report.bad_line}[/red]: {report.error}")
        raise typer.Exit(code=1)


@audit_app.command("verify")
def audit_verify(
    run_id: str = typer.Argument(
        None, help="A run id, a trace file or a folder of traces; omit for every trace in traces/."
    ),
) -> None:
    """Check every trace: hash chain, seal, database anchor and ending."""
    files = _trace_files(run_id)
    svc = _services()
    if not files and not (not run_id and svc.missing_trails()):
        console.print("No traces yet.")
        return
    table = Table(title="Audit trail")
    for col in ("Trace", "Events", "Result", "What was checked"):
        table.add_column(col)
    bad = 0
    for path in files:
        r = svc.verify_trace(path)
        if not r.ok:
            bad += 1
        where = f"line {r.bad_line}: " if r.bad_line else ""
        result = "[green]intact[/green]" if r.ok else f"[red]{where}{r.error}[/red]"
        table.add_row(path.stem, str(r.events), result, _how(r) if r.ok else "")
    if not run_id:
        # A trail deleted outright leaves no file to check: the database still remembers it.
        for name, events in svc.missing_trails():
            bad += 1
            table.add_row(
                name.removesuffix(".jsonl"),
                str(events),
                "[red]deleted: the database recorded this trail, the file is gone[/red]",
                "",
            )
    console.print(table)
    console.print(
        "[dim]Seals can only be checked with this Hearth's own secret. Trails made elsewhere"
        " (the committed evidence) get their chain and ending checked, and in this"
        " repository the signed manifest too (`hearth audit manifest` checks all of"
        " them).[/dim]"
    )
    raise typer.Exit(code=1 if bad else 0)


@audit_app.command("manifest")
def audit_manifest() -> None:
    """Check every committed trail against the signed manifest (Ed25519): the signature,
    then each trail's length and last hash. Catches a trail rewritten with fresh hashes."""
    from hearth.audit.manifest import MANIFEST_FILE, PUBLIC_KEY_FILE, check_all

    root = load_settings().home
    result = check_all(root)
    for name, why in result.errors:
        console.print(f"[red]{escape(name)}[/red]: {escape(why)}")
    if result.fingerprint:
        console.print(f"Public key ({PUBLIC_KEY_FILE}) fingerprint: {result.fingerprint}")
    if result.errors:
        _fail(f"{len(result.errors)} problem(s) against {MANIFEST_FILE}")
    if result.not_committed:
        console.print(
            f"[dim]{result.not_committed} trail(s) in those folders are not committed"
            " (your own runs): not part of the manifest.[/dim]"
        )
    console.print(
        f"[green]All {result.checked} committed trails match the signed manifest.[/green]"
        " Compare the fingerprint with the one in the README as submitted: a new key"
        " here would mean a new signer."
    )


@audit_app.command("sign")
def audit_sign(
    new_key: bool = typer.Option(
        False, "--new-key", help="Make a signing key first (kept in private/, git-ignored)."
    ),
) -> None:
    """Sign the committed trails: list each one's length and last hash in the manifest and
    sign it with the private key. After adding trails to traces/ or tests/: `git add` them,
    then sign (only trails git tracks are signed)."""
    from hearth.audit.manifest import MANIFEST_FILE, ManifestError, sign

    root = load_settings().home
    try:
        manifest = sign(root, new_key=new_key)
    except ManifestError as exc:
        _fail(str(exc))
    console.print(
        f"Signed {len(manifest['trails'])} trails into {MANIFEST_FILE}."
        f" Key fingerprint: {manifest['fingerprint']}"
    )


def _how(r: VerifyReport) -> str:
    parts = ["chain"]
    if r.seal == "verified":
        parts.append("seal")
    if r.anchored:
        parts.append("database anchor")
    if r.last_type == "run_finished":
        parts.append("ending")
    if r.signed:
        parts.append("signed manifest")
    note = {"not checked": "; seal not checked (made elsewhere)", "unsealed": "; unsealed (older)"}
    return " + ".join(parts) + note.get(r.seal, "")
