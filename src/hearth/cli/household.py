"""Your household and modes: setup, mode, sandbox, brief, reset, inspect."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import typer
from rich.markdown import Markdown
from rich.markup import escape
from rich.table import Table

from hearth.cli.common import (
    SEVERITY_STYLE,
    _fail,
    _shown,
    app,
    console,
)
from hearth.config import load_settings, resolve_home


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
    from hearth.app import SetupNeeded, reset_state

    if not yes:
        _fail("This deletes data/, out/ and the files in inbox/. Run again with --yes.")
    try:
        cleared = reset_state(load_settings())
    except SetupNeeded as exc:
        _fail(str(exc))
    console.print(f"Cleared: {', '.join(cleared) or 'nothing'}")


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
