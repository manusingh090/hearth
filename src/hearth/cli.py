"""Hearth command line.

Every command in PLAN.md exists here so the interface is fixed early. A command
that is not built yet says which block of the plan builds it and exits with 2.
"""

from __future__ import annotations

import re
import secrets
import shutil
import sys

import typer
from rich.console import Console
from rich.table import Table

from hearth import __version__
from hearth.config import load_settings, resolve_home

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


def _not_built(block: str) -> None:
    console.print(f"[yellow]Not built yet[/yellow]: planned in block {block} of PLAN.md.")
    raise typer.Exit(code=2)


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
    ]
    table = Table(title="hearth doctor")
    table.add_column("Check")
    table.add_column("OK")
    table.add_column("Detail")
    for name, ok, detail in checks:
        table.add_row(name, "[green]yes[/green]" if ok else "[red]no[/red]", detail)
    console.print(table)
    raise typer.Exit(code=0 if all(ok for _, ok, _ in checks) else 1)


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
def approve(approval_id: str) -> None:
    """Approve a pending irreversible action."""
    _not_built("B1/B3")


@app.command()
def deny(approval_id: str) -> None:
    """Deny a pending irreversible action."""
    _not_built("B1/B3")


@app.command()
def kill() -> None:
    """Stop every run now. Pending tool calls are cancelled, not finished."""
    _not_built("B1")


@app.command()
def resume(
    run_id: str = typer.Argument(None, help="Run to resume; omit to clear the kill flag."),
) -> None:
    """Clear the kill flag, or resume a run from its last finished stage."""
    _not_built("B1/B5")


@app.command()
def replay(run_id: str) -> None:
    """Rebuild a run's timeline from its audit trail."""
    _not_built("B1")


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


@audit_app.command("verify")
def audit_verify() -> None:
    """Check the hash chain of every trace."""
    _not_built("B1")
