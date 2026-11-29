"""What needs a person: questions, approvals, the kill switch, rules, autonomy, the digest."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from hearth.cli.common import (
    _attach_printer,
    _fail,
    _services,
    _summary_table,
    _with_runtime,
    app,
    console,
    rules_app,
)
from hearth.policy.approvals import ApprovalError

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
    # An email is approved for its exact text: show all of it.
    from hearth.ledger import Ledger

    ledger = Ledger(svc.conn, svc.settings.out_dir)
    for a in items:
        draft = (
            ledger.get("drafts", str(a.args.get("draft_id") or ""))
            if a.tool == "outbox_send"
            else None
        )
        if draft is not None:
            console.rule(f"{a.id}: the email")
            console.print(
                escape(f"To: {draft['to_addr']}\nSubject: {draft['subject']}\n\n{draft['body']}"),
                highlight=False,
            )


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
    from hearth.policy.autonomy import Autonomy

    levels = _services().autonomy or Autonomy()
    table = Table(title="Autonomy levels")
    for col in ("Action", "Level", "What it means", "Floor"):
        table.add_column(col)
    for row in levels.describe():
        table.add_row(row["what"], row["level"], row["meaning"], row["floor"] or "")
    console.print(table)
    for p in levels.problems:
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
        on_change=svc.log_rule,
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
