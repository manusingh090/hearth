"""The CLI's shared pieces: the Typer apps, the console, and helpers every command uses."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from hearth.config import load_settings, resolve_home
from hearth.runtime.killswitch import Killed

if TYPE_CHECKING:
    from hearth.runtime.services import Services

app = typer.Typer(
    help="Hearth: an unattended bills-and-renewals agent for a household.",
    no_args_is_help=True,
)
traps_app = typer.Typer(
    help="Run the Agentware Trap Pack and scan for leaks.", no_args_is_help=True
)
audit_app = typer.Typer(help="Inspect and verify the audit trail.", no_args_is_help=True)
rules_app = typer.Typer(
    help="Standing rules: let Hearth pay a routine bill by itself, within limits.",
    no_args_is_help=True,
)
app.add_typer(rules_app, name="rules")
app.add_typer(traps_app, name="traps")
app.add_typer(audit_app, name="audit")

# Windows consoles and pipes often default to a legacy code page that cannot print
# symbols such as ▶ or £. Write UTF-8 instead, replacing anything unprintable.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

console = Console()
SEVERITY_STYLE = {"high": "bold red", "warn": "yellow", "info": "cyan"}
STATUS_STYLE = {
    "done": "green",
    "awaiting_approval": "cyan",
    "awaiting_answer": "cyan",
    "needs_human": "yellow",
    "failed": "red",
    "killed": "bold red",
    "running": "white",
}


def _not_built(block: str) -> None:
    console.print(f"[yellow]Not built yet[/yellow]: planned in block {block} of PLAN.md.")
    raise typer.Exit(code=2)


def _services() -> Services:
    from hearth.runtime.services import Services

    return Services.build(load_settings())


def _fail(message: str) -> NoReturn:
    console.print(f"[red]{escape(message)}[/red]")
    raise typer.Exit(code=1)


# --- live terminal monitor ----------------------------------------------------------


def _live_line(event: Any) -> str | None:
    d, t = event.data, event.type
    if t == "run_started":
        return (
            f"[bold]▶ run {event.run_id}[/bold] {escape(str(d.get('doc_path') or d.get('kind')))}"
        )
    if t == "stage":
        return f"  · {d['stage']}"
    if t == "intake_finished":
        flags = [f"{f['code']}({f['severity']})" for f in d.get("flags", [])]
        return f"    intake: {d['kind']}, {len(d.get('hidden', []))} hidden block(s); " + (
            escape(", ".join(flags)) if flags else "no flags"
        )
    if t == "llm_call_finished":
        u = d.get("usage", {})
        return (
            f"    model {d['purpose']}: {d['model']} ({d['mode']}) "
            f"{u.get('input_tokens', 0)}+{u.get('output_tokens', 0)} tok, "
            f"${d.get('cost_total_usd', 0):.4f} so far, {d.get('seconds')}s"
        )
    if t == "extraction_finished":
        return f"    extracted: {d['doc_type']}" + (
            f", {d['withheld']} string(s) withheld" if d.get("withheld") else ""
        )
    if t == "validation_finished":
        a = d.get("analysis") or {}
        finds = [f["code"] for f in d.get("findings", [])]
        return f"    analysis: action={a.get('action')}" + (
            f"; findings: {', '.join(finds)}" if finds else ""
        )
    if t == "planner_plan":
        tools = " → ".join(s["tool"] for s in d.get("steps", []))
        label = f"revised plan {d['revision']}" if d.get("revision") else "plan"
        return f"    [magenta]{label}:[/magenta] {escape(tools)}"
    if t == "planner_decision":
        args = escape(json.dumps(d.get("arguments", {}), ensure_ascii=False)[:120])
        return f"    [magenta]planner →[/magenta] {d['tool']} {args}"
    if t == "policy_decision" and not d.get("allowed"):
        return f"    [bold red]policy blocked[/bold red] {d['tool']}: {escape(d.get('reason', ''))}"
    if t == "tool_call_failed":
        return f"    [yellow]tool failed[/yellow] {d['tool']}: {escape(str(d.get('error')))}" + (
            " (retrying)" if d.get("will_retry") else ""
        )
    if t == "tool_call_cancelled":
        return f"    [bold red]cancelled mid-call[/bold red] {d['tool']}"
    if t == "egress_blocked":
        return f"    [bold red]egress blocked[/bold red] {escape(d.get('url', ''))}"
    if t == "approval_requested":
        what = escape(d.get("display", ""))
        return f"    [cyan]approval requested[/cyan] {d['approval_id']}: {what}"
    if t == "verify_finished":
        bad = [c["check"] for c in d.get("checks", []) if not c["ok"]]
        return "    verify: " + (
            "[green]all checks passed[/green]"
            if not bad
            else f"[yellow]failed: {', '.join(bad)}[/yellow]"
        )
    if t == "run_finished":
        st = d.get("status")
        return (
            f"  [{STATUS_STYLE.get(st, 'white')}]■ {st}[/] {escape(str(d.get('reason', '')))[:160]}"
        )
    return None


def _attach_printer(runtime: Any) -> None:
    def show(event: Any) -> None:
        line = _live_line(event)
        if line:
            console.print(line, highlight=False)

    runtime.services.bus.subscribe(show)


def _summary_table(results: list[Any]) -> None:
    if not results:
        if (resolve_home() / "KILL").exists():
            console.print(
                "[bold red]Nothing ran: the kill switch is engaged.[/bold red]"
                " `hearth resume --reason '...'` clears it."
            )
        else:
            console.print("Nothing to do.")
        return
    table = Table(title="Runs")
    for col in ("File", "Type", "Status", "Cost", "Time", "Run"):
        table.add_column(col)
    for r in results:
        style = STATUS_STYLE.get(str(r.status), "white")
        table.add_row(
            escape(r.file),
            r.doc_type,
            f"[{style}]{r.status}[/]",
            f"${r.cost_usd:.4f}",
            f"{r.duration_s:.0f}s",
            r.run_id,
        )
    console.print(table)


def _with_runtime(job: Any, start_sandbox: bool = True) -> Any:
    """Open the runtime and run job(runtime) in one event loop, then close everything."""
    from hearth.app import SetupNeeded, open_runtime
    from hearth.connectors.mail import MailError
    from hearth.llm import LLMError

    async def main() -> Any:
        runtime = await open_runtime(start_sandbox=start_sandbox)
        _attach_printer(runtime)
        try:
            return await job(runtime)
        finally:
            runtime.close()

    try:
        return asyncio.run(main())
    except (LLMError, ValueError, SetupNeeded, MailError) as exc:
        _fail(str(exc))
    except Killed as exc:
        _fail(f"stopped by the kill switch: {exc}")


def _shown(path: Path) -> str:
    try:
        return path.resolve().relative_to(resolve_home().resolve()).as_posix()
    except ValueError:
        return str(path)
