"""Getting started: version, init, doctor, models."""

from __future__ import annotations

import asyncio
import re
import secrets
import shutil
import sys
from typing import Any

import typer
from rich.markup import escape
from rich.table import Table

from hearth import __version__
from hearth.cli.common import (
    _fail,
    _shown,
    app,
    console,
)
from hearth.config import load_settings, resolve_home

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
        # Real mode signs in and straight back out (nothing read, nothing sent), so a
        # password the provider refuses shows up here. Trial mode's test server runs only
        # while Hearth does, so there doctor checks the settings alone.
        from hearth.connectors.mail import sign_in_problem

        imap_problem = sign_in_problem(s, "imap") if s.mail_ready and not s.trial else None
        smtp_problem = sign_in_problem(s, "smtp") if s.smtp_ready and not s.trial else None
        signed_in = "" if s.trial else ": signed in and out, nothing read"
        checks += [
            (
                "Mailbox (read-only)",
                s.mail_ready and imap_problem is None,
                (
                    f"{s.imap_user} on {s.imap_host}/{s.imap_folder}"
                    + (f": {imap_problem}" if imap_problem else signed_in)
                )
                if s.mail_ready
                else "set HEARTH_IMAP_USER and HEARTH_IMAP_PASSWORD (see REAL_LIFE.md)",
            ),
            (
                "Email to you",
                s.smtp_ready and smtp_problem is None,
                (
                    f"{s.household_email} via {s.smtp_host}:{s.smtp_port}"
                    + (
                        f": {smtp_problem}"
                        if smtp_problem
                        else ("" if s.trial else ": signed in and out, nothing sent")
                    )
                )
                if s.smtp_ready
                else "set HEARTH_SMTP_PASSWORD (or HEARTH_IMAP_PASSWORD) and"
                " HEARTH_HOUSEHOLD_EMAIL",
            ),
        ]
    else:
        checks.append(("Trap Pack", (s.trap_pack_dir / "traps").is_dir(), str(s.trap_pack_dir)))
    # The KILL file, and the control log: a kill whose file was deleted is still a kill
    # (every Hearth puts the file back), so doctor says what `hearth run` will do.
    from hearth.app import control_missing
    from hearth.runtime.control import ControlLog, control_path

    try:
        logged = ControlLog(control_path(s), s.traces_dir).open_kill()
    except (OSError, ValueError):
        logged = None
    gone = control_missing(s)
    stopped = (s.home / "KILL").exists() or logged is not None or gone is not None
    checks += [
        (
            "Kill switch",
            not stopped,
            "engaged: run `hearth resume --reason`"
            + (
                f" ({gone})"
                if gone
                else " (the KILL file was deleted, but no one resumed)"
                if stopped and not (s.home / "KILL").exists()
                else ""
            )
            if stopped
            else "clear",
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
