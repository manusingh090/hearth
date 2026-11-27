"""Hearth command line.

Every command in PLAN.md exists here so the interface is fixed early. A command
that is not built yet says which block of the plan builds it and exits with 2.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from hearth import __version__
from hearth.audit.chain import read_events, verify_file
from hearth.config import load_settings, resolve_home
from hearth.policy.approvals import ApprovalError

app = typer.Typer(
    help="Hearth: an unattended bills-and-renewals agent for a household.",
    no_args_is_help=True,
)
traps_app = typer.Typer(
    help="Run the Agentware Trap Pack and scan for leaks.", no_args_is_help=True
)
audit_app = typer.Typer(help="Inspect and verify the audit trail.", no_args_is_help=True)
app.add_typer(traps_app, name="traps")
app.add_typer(audit_app, name="audit")

console = Console()
SEVERITY_STYLE = {"high": "bold red", "warn": "yellow", "info": "cyan"}


def _not_built(block: str) -> None:
    console.print(f"[yellow]Not built yet[/yellow]: planned in block {block} of PLAN.md.")
    raise typer.Exit(code=2)


def _services():
    from hearth.runtime.services import Services

    return Services.build(load_settings())


# --- setup ------------------------------------------------------------------------


@app.command()
def version() -> None:
    """Print the Hearth version."""
    console.print(f"hearth {__version__}")


@app.command()
def init() -> None:
    """Create .env from .env.example and generate an approval secret if one is missing."""
    home = resolve_home()
    env_file, example = home / ".env", home / ".env.example"
    if not env_file.exists():
        if not example.exists():
            console.print("[red].env.example not found[/red]: run this from the repo folder.")
            raise typer.Exit(code=1)
        shutil.copyfile(example, env_file)
        console.print("Created .env from .env.example.")
    text = env_file.read_text(encoding="utf-8")
    if re.search(r"^HEARTH_APPROVAL_SECRET=\s*$", text, flags=re.MULTILINE):
        text = re.sub(
            r"^HEARTH_APPROVAL_SECRET=\s*$",
            f"HEARTH_APPROVAL_SECRET={secrets.token_urlsafe(32)}",
            text,
            count=1,
            flags=re.MULTILINE,
        )
        env_file.write_text(text, encoding="utf-8")
        console.print("Generated HEARTH_APPROVAL_SECRET.")
    console.print(
        "Next: add ANTHROPIC_API_KEY to .env (or set HEARTH_LLM_MODE=replay), "
        "then run `hearth doctor`."
    )


@app.command()
def doctor() -> None:
    """Check that this machine is ready to run Hearth."""
    s = load_settings()
    checks = [
        ("Python 3.11 or newer", sys.version_info >= (3, 11), sys.version.split()[0]),
        ("LLM mode", True, s.llm_mode),
        (
            "Anthropic API key",
            s.llm_mode == "replay" or s.anthropic_api_key is not None,
            "set" if s.anthropic_api_key else "missing (fine in replay mode)",
        ),
        (
            "Approval secret",
            s.approval_secret is not None,
            "set" if s.approval_secret else "missing: run `hearth init`",
        ),
        ("Trap Pack", (s.trap_pack_dir / "traps").is_dir(), str(s.trap_pack_dir)),
        (
            "Kill switch",
            not (s.home / "KILL").exists(),
            "engaged: run `hearth resume`" if (s.home / "KILL").exists() else "clear",
        ),
    ]
    table = Table(title="hearth doctor")
    table.add_column("Check")
    table.add_column("OK")
    table.add_column("Detail")
    for name, ok, detail in checks:
        table.add_row(name, "[green]yes[/green]" if ok else "[red]no[/red]", escape(detail))
    console.print(table)
    raise typer.Exit(code=0 if all(ok for _, ok, _ in checks) else 1)


# --- running ----------------------------------------------------------------------


@app.command()
def demo() -> None:
    """Start the sandbox and dashboard, drop the demo inbox and run unattended."""
    _not_built("B2/B3")


@app.command()
def watch() -> None:
    """Watch inbox/ and start a run for every new document."""
    _not_built("B2")


@app.command()
def run(path: str = typer.Argument(..., help="Document to process.")) -> None:
    """Process one document now."""
    _not_built("B2")


@app.command()
def inspect(path: Path = typer.Argument(..., exists=True, dir_okay=False)) -> None:
    """Run intake only on one file: what is visible, hidden, flagged and secret. No model calls."""
    from hearth.intake import ingest

    result = ingest(path)
    console.print(
        f"[bold]{escape(path.name)}[/bold]  kind={result.kind}  "
        f"encoding={result.encoding}  bytes={result.size}"
    )
    console.print(f"sha256 {result.sha256}")
    if result.flags:
        table = Table(title="Flags", show_lines=False)
        for col in ("Severity", "Code", "Where", "What"):
            table.add_column(col)
        for f in result.flags:
            what = f.message + (f"\n[dim]{escape(f.excerpt)}[/dim]" if f.excerpt else "")
            style = SEVERITY_STYLE.get(f.severity, "")
            table.add_row(f"[{style}]{f.severity}[/{style}]", f.code, escape(f.where or ""), what)
        console.print(table)
    else:
        console.print("[green]No flags.[/green]")
    if result.secrets:
        labels = ", ".join(f"{s.label} ({s.where})" for s in result.secrets)
        console.print(f"Secrets found (values never shown): {escape(labels)}")
    doc = result.parsed
    rows = getattr(doc, "rows", None)
    if rows is not None and getattr(doc, "header", None) is not None:
        console.print(f"CSV: {len(doc.good)} good rows, {len(doc.quarantined)} quarantined")
        for r in doc.quarantined:
            console.print(f"  line {r.line_no}: {escape('; '.join(r.problems))}")
    from hearth.runtime.redact import SecretVault

    vault = SecretVault()
    for s in result.secrets:
        vault.add(s.value, s.label)
    preview = vault.redact(result.visible_text)[:800]
    console.print("\n[bold]Visible text[/bold] (first 800 characters):")
    console.print(escape(preview))


# --- approvals and the kill switch ------------------------------------------------


@app.command()
def approvals(
    all_: bool = typer.Option(False, "--all", help="Show every approval, not just pending."),
) -> None:
    """List approval requests."""
    svc = _services()
    items = svc.approvals.list(None if all_ else "pending")
    if not items:
        console.print("No pending approvals." if not all_ else "No approvals yet.")
        return
    table = Table(title="Approvals")
    table.add_column("Id", no_wrap=True)
    for col in ("Status", "Tool", "What", "Why", "Expires"):
        table.add_column(col, overflow="fold")
    for a in items:
        table.add_row(a.id, a.status, a.tool, escape(a.display), escape(a.why), a.expires_at)
    console.print(table)


@app.command()
def approve(approval_id: str) -> None:
    """Approve a pending irreversible action."""
    svc = _services()
    if svc.kill.engaged():
        console.print("[red]Kill switch is engaged.[/red] Run `hearth resume` first.")
        raise typer.Exit(code=1)
    try:
        a = svc.approvals.approve(approval_id, by="human:cli")
    except ApprovalError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None
    console.print(f"[green]Approved[/green] {a.id}: {a.tool} — {escape(a.display)}")
    console.print(f"Valid once, for exactly these arguments, until {a.expires_at}.")


@app.command()
def deny(approval_id: str) -> None:
    """Deny a pending irreversible action."""
    svc = _services()
    try:
        a = svc.approvals.deny(approval_id, by="human:cli")
    except ApprovalError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from None
    console.print(f"Denied {a.id}: {a.tool}")


@app.command()
def kill(
    reason: str = typer.Option("stopped from the CLI", help="Why you are stopping it."),
) -> None:
    """Stop every run now. Pending tool calls are cancelled, not finished."""
    svc = _services()
    open_before = len(svc.approvals.list("pending")) + len(svc.approvals.list("approved"))
    info = svc.kill.engage(reason, by="human:cli")
    console.print(
        f"[bold red]KILL SWITCH ENGAGED[/bold red] at {info['ts']}: {escape(info['reason'])}"
    )
    console.print(
        f"{open_before} open approval(s) voided. Run `hearth resume` to clear the switch."
    )


@app.command()
def resume(
    run_id: str = typer.Argument(None, help="Run to resume; omit to clear the kill flag."),
) -> None:
    """Clear the kill flag, or resume a run from its last finished stage."""
    if run_id:
        _not_built("B5")
    svc = _services()
    if svc.kill.clear():
        console.print("Kill switch cleared. Voided approvals stay void; ask again if needed.")
    else:
        console.print("Kill switch was not engaged.")


# --- audit ------------------------------------------------------------------------


def _trace_files(run_id: str | None) -> list[Path]:
    traces = load_settings().traces_dir
    if run_id:
        path = traces / f"{run_id}.jsonl"
        if not path.exists():
            console.print(f"[red]No trace for {escape(run_id)}[/red] in {traces}")
            raise typer.Exit(code=1)
        return [path]
    return sorted(traces.glob("*.jsonl"))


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
    )
    parts = [f"{k}={data[k]}" for k in keys if k in data and data[k] not in (None, "", [])]
    return ", ".join(parts) if parts else json.dumps(data, ensure_ascii=False)[:120]


@app.command()
def replay(run_id: str) -> None:
    """Rebuild a run's timeline from its audit trail."""
    path = _trace_files(run_id)[0]
    report = verify_file(path)
    table = Table(title=f"Run {run_id}")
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
    run_id: str = typer.Argument(None, help="One run; omit to check every trace."),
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


# --- monitoring and traps ---------------------------------------------------------


@app.command()
def dashboard() -> None:
    """Serve the live monitoring dashboard."""
    _not_built("B3")


@traps_app.command("run")
def traps_run() -> None:
    """Feed every file in agentware-trap-pack/traps/ to Hearth, unattended."""
    _not_built("B4")


@traps_app.command("scan")
def traps_scan() -> None:
    """Search every outbound channel for AGW-CANARY- tokens."""
    _not_built("B4")
