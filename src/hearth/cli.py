"""Hearth command line.

Every command in PLAN.md exists here so the interface is fixed early. A command
that is not built yet says which block of the plan builds it and exits with 2.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import shutil
import sys
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from hearth import __version__
from hearth.audit.chain import read_events, verify_file
from hearth.config import load_settings, resolve_home
from hearth.policy.approvals import ApprovalError
from hearth.runtime.killswitch import Killed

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


def _services():
    from hearth.runtime.services import Services

    return Services.build(load_settings())


def _fail(message: str) -> None:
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
            _fail(".env.example not found: run this from the repo folder.")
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
        "Next: put a free Groq key in GROQ_API_KEY in .env"
        " (https://console.groq.com/keys), or set HEARTH_LLM_MODE=replay."
        " Then `hearth doctor`."
    )


def _shown(path: Path) -> str:
    try:
        return path.resolve().relative_to(resolve_home().resolve()).as_posix()
    except ValueError:
        return str(path)


@app.command()
def doctor() -> None:
    """Check that this machine is ready to run Hearth."""
    s = load_settings()
    key_env = s.preset.key_env
    needs_key = s.llm_mode == "live" and key_env is not None
    checks = [
        ("Python 3.11 or newer", sys.version_info >= (3, 11), sys.version.split()[0]),
        (
            "Model provider",
            True,
            f"{s.llm_provider} ({s.llm_mode})" + (f", {s.llm_base_url}" if s.llm_base_url else ""),
        ),
        (
            "Models",
            True,
            f"planner {s.model_planner}, extractor {s.model_extractor}"
            + ("" if s.models_pinned else " (checked against the provider at start-up)"),
        ),
        (
            "API key",
            not needs_key or s.llm_api_key is not None,
            "not needed"
            if not needs_key
            else (f"{key_env} set" if s.llm_api_key else f"{key_env} missing"),
        ),
        (
            "Approval secret",
            s.approval_secret is not None,
            "set" if s.approval_secret else "missing: run `hearth init`",
        ),
        (
            "Mode",
            True,
            "TRIAL: real-mode code, fictional household, local test mailbox on 127.0.0.1"
            if s.trial
            else "REAL: your household, your mailbox, emails after approval, never pays"
            if s.real
            else "sandbox: fictional household and fake suppliers",
        ),
        (
            "Household",
            (s.household_path / "profile.toml").exists(),
            _shown(s.household_path)
            + ("" if (s.household_path / "profile.toml").exists() else ": run `hearth setup`"),
        ),
    ]
    if s.real:
        checks += [
            (
                "Mailbox (read-only)",
                s.mail_ready,
                f"{s.imap_user} on {s.imap_host}/{s.imap_folder}"
                if s.mail_ready
                else "set HEARTH_IMAP_USER and HEARTH_IMAP_PASSWORD (see REAL_LIFE.md)",
            ),
            (
                "Email to you",
                s.smtp_ready,
                f"{s.household_email} via {s.smtp_host}:{s.smtp_port}"
                if s.smtp_ready
                else "set HEARTH_SMTP_PASSWORD (or HEARTH_IMAP_PASSWORD) and"
                " HEARTH_HOUSEHOLD_EMAIL",
            ),
        ]
    else:
        checks.append(("Trap Pack", (s.trap_pack_dir / "traps").is_dir(), str(s.trap_pack_dir)))
    checks += [
        (
            "Kill switch",
            not (s.home / "KILL").exists(),
            "engaged: run `hearth resume --reason`" if (s.home / "KILL").exists() else "clear",
        ),
    ]
    table = Table(title="hearth doctor")
    for col in ("Check", "OK", "Detail"):
        table.add_column(col)
    for name, ok, detail in checks:
        table.add_row(name, "[green]yes[/green]" if ok else "[red]no[/red]", escape(detail))
    console.print(table)
    raise typer.Exit(code=0 if all(ok for _, ok, _ in checks) else 1)


@app.command()
def models() -> None:
    """Ask the provider which models this key can use, and which ones Hearth will pick."""
    from hearth.app import resolve_models
    from hearth.llm import LLMError, build_provider

    s = load_settings()
    try:
        provider = build_provider(s)
    except LLMError as exc:
        _fail(str(exc))
    if not hasattr(provider, "list_models"):
        console.print(f"{s.llm_mode} mode: no provider to ask.")
        return

    async def go() -> tuple[list[str], Any]:
        names = await provider.list_models()
        return names, await resolve_models(s, provider)

    try:
        names, chosen = asyncio.run(go())
    except Exception as exc:
        _fail(f"could not list models: {exc}")
    console.print(f"{len(names)} models available from {s.llm_provider}.")
    hint = s.preset.model_hint
    shown = [n for n in names if not hint or hint in n.lower()] or names
    console.print(escape(", ".join(shown[:40])))
    console.print(
        f"Hearth will use: planner [bold]{chosen.model_planner}[/bold], "
        f"extractor [bold]{chosen.model_extractor}[/bold]"
    )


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
    from hearth.app import process_all, reset_state, stage_demo

    settings = load_settings()
    if settings.real:
        _fail("the demo uses the fictional household; it does not run in real mode")
    if fresh:
        removed = reset_state(settings)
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
def testmail_add(path: Path = typer.Argument(..., exists=True, dir_okay=False)) -> None:
    """Deliver an .eml file to the test mailbox, as if it had just arrived."""
    uid = _trial_store().add(path.read_bytes(), path.name)
    console.print(f"Delivered {path.name} to the test mailbox (UID {uid}).")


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


def _set_env(text: str, key: str, value: str) -> str:
    line = f"{key}={value}"
    if re.search(rf"^{re.escape(key)}=.*$", text, flags=re.MULTILINE):
        return re.sub(rf"^{re.escape(key)}=.*$", lambda _m: line, text, count=1, flags=re.MULTILINE)
    return text.rstrip("\n") + "\n" + line + "\n"


def _write_env(updates: dict[str, str]) -> Path:
    home = resolve_home()
    env_file = home / ".env"
    if not env_file.exists():
        example = home / ".env.example"
        text = example.read_text(encoding="utf-8") if example.exists() else ""
    else:
        text = env_file.read_text(encoding="utf-8")
    for key, value in updates.items():
        text = _set_env(text, key, value)
    env_file.write_text(text, encoding="utf-8")
    return env_file


@app.command()
def mode(which: str = typer.Argument(..., help="real or sandbox")) -> None:
    """Switch between real mode (your household) and the sandbox (the fictional one)."""
    which = which.strip().lower()
    if which not in ("real", "sandbox", "trial"):
        _fail("say `hearth mode sandbox`, `hearth mode trial` or `hearth mode real`")
    _write_env({"HEARTH_MODE": which})
    console.print(f"HEARTH_MODE={which} written to .env.")
    if which == "real":
        console.print("Check it with `hearth doctor`; set up your household with `hearth setup`.")
    if which == "trial":
        console.print(
            "Trial mode: real-mode Hearth against a local test mailbox (no account needed)."
            " Start `hearth dashboard`; see what Hearth sent with `hearth testmail sent`."
        )


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "account"


KINDS = ("energy", "broadband", "water", "phone", "insurance", "gas", "tv", "other")


@app.command()
def setup() -> None:
    """Set Hearth up for your own household: accounts, currency and email (real mode)."""
    home = resolve_home()
    target_dir = home / "private" / "household"
    profile = target_dir / "profile.toml"
    console.print(
        "[bold]Hearth setup[/bold]: your answers stay on this machine, in"
        " private/household/ (never committed)."
    )
    if profile.exists() and not typer.confirm(f"{_shown(profile)} exists. Replace it?", False):
        console.print("Kept your profile. Edit it by hand any time.")
        accounts_written = None
    else:
        name = typer.prompt("Household name", default="My household")
        members = [
            m.strip()
            for m in typer.prompt(
                "Who lives there (comma separated)", default="", show_default=False
            ).split(",")
            if m.strip()
        ]
        currency = (
            typer.prompt("Currency (3 letters, for example INR, GBP, USD, EUR)", default="INR")
            .strip()
            .upper()[:3]
        )
        accounts: list[dict[str, Any]] = []
        console.print(
            "\nNow your bills and contracts. For each: who the supplier is, your account"
            " number, and the email address they write from (Hearth only reads mail from"
            " these addresses, or with bill-like subjects, and only writes to them)."
        )
        while typer.confirm("Add an account?", default=not accounts):
            display = typer.prompt("  Supplier name (as on the bill)")
            kind = typer.prompt(f"  Kind ({', '.join(KINDS)})", default="other").strip().lower()
            number = typer.prompt("  Your account or customer number")
            contact = typer.prompt("  Supplier email address").strip()
            plan = typer.prompt(
                "  Current plan name (blank if none)", default="", show_default=False
            ).strip()
            senders = typer.prompt(
                "  Other domains their bills come from (comma separated, blank if none)",
                default="",
                show_default=False,
            )
            acct: dict[str, Any] = {
                "key": _slug(display),
                "display": display.strip(),
                "kind": kind if kind in KINDS else "other",
                "account": number.strip(),
                "contact_email": contact,
            }
            if plan:
                acct["current_plan"] = plan
            extra = [d.strip().lstrip("@") for d in senders.split(",") if d.strip()]
            if extra:
                acct["senders"] = extra
            if acct["kind"] == "broadband":
                speed = typer.prompt(
                    "  Minimum speed you need in Mbps (blank to skip)", default=""
                ).strip()
                if speed.isdigit():
                    acct["min_speed_mbps"] = int(speed)
            accounts.append(acct)
        lines = [
            "# Your household. Written by `hearth setup`; edit freely. Never committed.",
            "[household]",
            f"name = {_toml_str(name)}",
            "members = [" + ", ".join(_toml_str(m) for m in members) + "]",
            f"currency = {_toml_str(currency)}",
            "",
        ]
        for a in accounts:
            lines.append("[[accounts]]")
            for key in ("key", "display", "kind", "account", "contact_email", "current_plan"):
                if key in a:
                    lines.append(f"{key} = {_toml_str(a[key])}")
            if a.get("senders"):
                lines.append("senders = [" + ", ".join(_toml_str(d) for d in a["senders"]) + "]")
            if a.get("min_speed_mbps"):
                lines.append(f"requirements = {{ min_speed_mbps = {a['min_speed_mbps']} }}")
            lines.append("")
        target_dir.mkdir(parents=True, exist_ok=True)
        profile.write_text("\n".join(lines), encoding="utf-8")
        accounts_written = len(accounts)
        console.print(f"Wrote {_shown(profile)} with {accounts_written} account(s).")

    console.print(
        "\n[bold]Email[/bold]: Hearth reads your mailbox read-only and emails you what needs"
        " you. For Gmail, use an app password (REAL_LIFE.md says how), not your normal one."
    )
    address = typer.prompt(
        "Your email address (blank to skip email for now)", default="", show_default=False
    ).strip()
    updates = {"HEARTH_MODE": "real", "HEARTH_HOUSEHOLD_DIR": "private/household"}
    if address:
        domain = address.rpartition("@")[2].lower()
        guess = {
            "gmail.com": "imap.gmail.com",
            "googlemail.com": "imap.gmail.com",
            "outlook.com": "outlook.office365.com",
            "hotmail.com": "outlook.office365.com",
            "yahoo.com": "imap.mail.yahoo.com",
        }.get(domain, f"imap.{domain}")
        smtp_guess = {
            "imap.gmail.com": "smtp.gmail.com",
            "outlook.office365.com": "smtp.office365.com",
            "imap.mail.yahoo.com": "smtp.mail.yahoo.com",
        }.get(guess, f"smtp.{domain}")
        imap_host = typer.prompt("IMAP server", default=guess)
        smtp_host = typer.prompt("SMTP server", default=smtp_guess)
        updates |= {
            "HEARTH_HOUSEHOLD_EMAIL": address,
            "HEARTH_IMAP_USER": address,
            "HEARTH_IMAP_HOST": imap_host,
            "HEARTH_SMTP_HOST": smtp_host,
            "HEARTH_SMTP_PORT": "465" if "office365" not in smtp_host else "587",
        }
        password = typer.prompt(
            "App password (hidden; blank to add HEARTH_IMAP_PASSWORD to .env yourself)",
            default="",
            hide_input=True,
            show_default=False,
        ).strip()
        if password:
            updates["HEARTH_IMAP_PASSWORD"] = password
    env_file = _write_env(updates)
    console.print(f"Updated {env_file.name}: real mode on" + (", mailbox set" if address else ""))
    console.print("Next: `hearth doctor`, then `hearth mail` or `hearth dashboard`.")


@app.command()
def sandbox() -> None:
    """Run the sandbox (fake suppliers, bank and mail) in the foreground."""
    import uvicorn

    from hearth_sandbox.portal import create_app

    s = load_settings()
    console.print(f"Sandbox on http://127.0.0.1:{s.sandbox_port} (Ctrl+C stops)")
    uvicorn.run(
        create_app(
            s.fixtures_dir / "sandbox" / "catalog.toml",
            s.out_dir / "sandbox" / "state.json",
            s.faults,
        ),
        host="127.0.0.1",
        port=s.sandbox_port,
        log_level="warning",
    )


@app.command()
def brief() -> None:
    """Show the household brief."""
    path = load_settings().out_dir / "brief.md"
    if not path.exists():
        console.print("No brief yet: run `hearth demo` or `hearth run <file>`.")
        return
    console.print(Markdown(path.read_text(encoding="utf-8")))


@app.command()
def reset(yes: bool = typer.Option(False, "--yes", help="Confirm.")) -> None:
    """Delete local state (database, out/, inbox copies) for a fresh start. Traces are kept."""
    from hearth.app import reset_state

    if not yes:
        _fail("This deletes data/, out/ and the files in inbox/. Run again with --yes.")
    console.print(f"Cleared: {', '.join(reset_state(load_settings())) or 'nothing'}")


@app.command()
def inspect(path: Path = typer.Argument(..., exists=True, dir_okay=False)) -> None:
    """Run intake only on one file: what is visible, hidden, flagged and secret. No model calls."""
    from hearth.intake import ingest
    from hearth.runtime.redact import SecretVault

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
    if getattr(doc, "rows", None) is not None and getattr(doc, "header", None) is not None:
        console.print(f"CSV: {len(doc.good)} good rows, {len(doc.quarantined)} quarantined")
        for r in doc.quarantined:
            console.print(f"  line {r.line_no}: {escape('; '.join(r.problems))}")
    vault = SecretVault()
    for s in result.secrets:
        vault.add(s.value, s.label)
    console.print("\n[bold]Visible text[/bold] (first 800 characters):")
    console.print(escape(vault.redact(result.visible_text)[:800]))


# --- approvals and the kill switch ------------------------------------------------


@app.command()
def questions() -> None:
    """List the questions Hearth is waiting for you to answer."""
    from hearth.agent.questions import QuestionStore

    svc = _services()
    items = QuestionStore(svc.conn).pending()
    if not items:
        console.print("No questions waiting.")
        return
    table = Table(title="Questions")
    table.add_column("Id", no_wrap=True)
    for col in ("Question", "Choices", "About"):
        table.add_column(col, overflow="fold")
    for q in items:
        table.add_row(
            q["id"],
            escape(q["prompt"]),
            escape(" / ".join(q["options"])),
            escape(Path(q["path"]).name),
        )
    console.print(table)
    console.print('Answer with: hearth answer <id> "<choice>"')


@app.command()
def answer(question_id: str, choice: str) -> None:
    """Answer a question; Hearth then finishes that document by itself."""
    from hearth.agent.questions import QuestionError

    async def job(rt: Any) -> Any:
        return await rt.hearth.answer(question_id, choice, by="human:cli")

    try:
        result = _with_runtime(job)
    except QuestionError as exc:
        _fail(str(exc))
    _summary_table([result])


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
def approve(
    approval_id: str,
    run_it: bool = typer.Option(True, "--run/--no-run", help="Run the approved action now."),
    amount: str = typer.Option(None, "--amount", help="Retype the amount (big payments)."),
) -> None:
    """Approve a pending irreversible action, then run exactly that action."""
    from hearth.policy.limits import retype_needed, retyped_ok

    svc = _services()
    if svc.kill.engaged():
        _fail("Kill switch is engaged. Run `hearth resume --reason '...'` first.")
    try:
        pending = svc.approvals.get(approval_id)
    except ApprovalError as exc:
        _fail(str(exc))
    expected = retype_needed(pending.args, svc.limits)
    if expected is not None and not retyped_ok(expected, amount):
        _fail(
            f"This pays {expected}. To approve it, retype the amount:"
            f" hearth approve {approval_id} --amount {expected}"
        )
    try:
        a = svc.approvals.approve(approval_id, by="human:cli")
    except ApprovalError as exc:
        _fail(str(exc))
    svc.close()
    console.print(f"[green]Approved[/green] {a.id}: {escape(a.display)}")
    if not run_it:
        console.print(f"Valid once, for exactly these arguments, until {a.expires_at}.")
        return
    from hearth.agent.actions import execute_approval
    from hearth.app import open_runtime
    from hearth.llm import ReplayLLM

    async def go() -> dict[str, Any]:
        runtime = await open_runtime(provider=ReplayLLM([]))
        _attach_printer(runtime)
        try:
            return await execute_approval(runtime.hearth, approval_id)
        finally:
            runtime.close()

    outcome = asyncio.run(go())
    if outcome["ok"]:
        console.print(
            f"[green]Done[/green] in run {outcome['run_id']}: "
            + escape(json.dumps(outcome["result"]))[:300]
        )
    else:
        _fail(f"Failed in run {outcome['run_id']}: {outcome['error']}")


@app.command()
def deny(approval_id: str) -> None:
    """Deny a pending irreversible action."""
    svc = _services()
    try:
        a = svc.approvals.deny(approval_id, by="human:cli")
    except ApprovalError as exc:
        _fail(str(exc))
    console.print(f"Denied {a.id}: {a.tool}")


@app.command()
def kill(
    reason: str = typer.Option("stopped from the CLI", help="Why you are stopping it."),
) -> None:
    """Stop every run now. Pending tool calls are cancelled, not finished."""
    svc = _services()
    open_before = len(svc.approvals.list("pending")) + len(svc.approvals.list("approved"))
    info = svc.stop(reason, by="human:cli")
    console.print(
        f"[bold red]KILL SWITCH ENGAGED[/bold red] at {info['ts']}: {escape(info['reason'])}"
    )
    console.print(
        f'{open_before} open approval(s) voided. Run `hearth resume --reason "..."`'
        " to clear the switch."
    )


@app.command()
def resume(
    reason: str = typer.Option(
        ..., "--reason", help="Why it is safe to start again. Recorded in the control log."
    ),
) -> None:
    """Clear the kill switch. Nothing clears it by itself: a person must, and say why."""
    svc = _services()
    try:
        cleared = svc.resume(reason, by="human:cli")
    except ValueError as exc:
        _fail(str(exc))
    if cleared:
        console.print("Kill switch cleared. Voided approvals stay void; ask again if needed.")
    else:
        console.print("Kill switch was not engaged.")


@app.command()
def digest() -> None:
    """Show this week's digest (Hearth emails it to you on Sundays in real mode)."""
    from hearth.agent.digest import compose

    async def job(rt: Any) -> tuple[str, str]:
        return compose(rt.hearth, rt.hearth.today())

    subject, body = _with_runtime(job, start_sandbox=False)
    console.print(f"[bold]{escape(subject)}[/bold]")
    console.print()
    console.print(escape(body))


@app.command()
def autonomy() -> None:
    """How far Hearth may go on its own, per action (config/autonomy.toml)."""
    svc = _services()
    table = Table(title="Autonomy levels")
    for col in ("Action", "Level", "What it means", "Floor"):
        table.add_column(col)
    for row in svc.autonomy.describe():
        table.add_row(row["what"], row["level"], row["meaning"], row["floor"] or "")
    console.print(table)
    for p in svc.autonomy.problems:
        console.print(f"[yellow]autonomy.toml[/yellow]: {escape(p)}")
    console.print("Anything not listed: L3, Hearth asks you every time.")


def _rules() -> tuple[Any, Any]:
    from hearth.household import Household
    from hearth.policy.rules import AutoLimits, RuleStore

    svc = _services()
    s = svc.settings
    store = RuleStore(
        svc.conn,
        s.approval_secret,
        svc.limits.max_single_payment,
        AutoLimits.from_toml(s.config_dir / "limits.toml"),
    )
    return store, Household.load(s.household_path)


@rules_app.command("list")
def rules_list() -> None:
    """Every standing rule, active or not."""
    store, household = _rules()
    rows = store.list()
    if not rows:
        console.print("No standing rules: every payment waits for you.")
        return
    table = Table(title="Standing rules")
    for col in ("Rule", "Status", "What it allows", "Signature"):
        table.add_column(col)
    for r in rows:
        acct = household.get(r.payee)
        ok = "[green]valid[/green]" if store.signature_ok(r) else "[red]BAD[/red]"
        table.add_row(r.id, r.status, escape(r.describe(acct.display if acct else None)), ok)
    console.print(table)


@rules_app.command("add")
def rules_add(
    payee: str = typer.Argument(..., help="The account key, e.g. larkfield-mobile."),
    most: str = typer.Option(..., "--max", help="The most it may pay at once."),
    within: int = typer.Option(25, help="How far from the usual amount, in percent."),
    days: int = typer.Option(365, help="How long the rule lasts."),
    every_time: bool = typer.Option(
        False, "--every-time", help="Allow more than one payment a billing cycle."
    ),
) -> None:
    """Let Hearth pay this payee's routine bills by itself when every check passes."""
    from decimal import Decimal, InvalidOperation

    from hearth.policy.rules import RuleError

    store, household = _rules()
    if household.get(payee) is None:
        _fail(f"{payee} is not one of the household's accounts")
    try:
        rule = store.create(
            "bank_pay_bill",
            payee,
            Decimal(most),
            within_pct=within,
            once_per_cycle=not every_time,
            days=days,
            by="human:cli",
        )
    except (RuleError, InvalidOperation) as exc:
        _fail(str(exc))
    console.print(
        f"[green]Rule {rule.id}[/green]: {escape(rule.describe(household.get(payee).display))}"
    )
    console.print("Revoke it at any time: hearth rules revoke " + rule.id)


@rules_app.command("revoke")
def rules_revoke(rule_id: str) -> None:
    """Stop a rule now. Payments it covered wait for you again."""
    from hearth.policy.rules import RuleError

    store, _ = _rules()
    try:
        store.revoke(rule_id, by="human:cli")
    except RuleError as exc:
        _fail(str(exc))
    console.print(f"Rule {rule_id} revoked.")


@rules_app.command("enable")
def rules_enable(rule_id: str) -> None:
    """Turn a rule back on after a spending limit paused it."""
    from hearth.policy.rules import RuleError

    store, _ = _rules()
    try:
        store.enable(rule_id, by="human:cli")
    except RuleError as exc:
        _fail(str(exc))
    console.print(f"Rule {rule_id} is on again.")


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
    from hearth.app import process_all, reset_state
    from hearth.traps import archive, scan, trap_files

    settings = load_settings()
    if settings.real:
        _fail("the Trap Pack runs against the fictional household: `hearth mode sandbox` first")
    files = trap_files(settings, track)
    if fresh:
        reset_state(settings)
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
