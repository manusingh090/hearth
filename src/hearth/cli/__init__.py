"""Hearth command line: `hearth --help` lists every command.

One module per area. Each registers its commands on the shared app (cli/common.py)
when imported; the import order below is the order `hearth --help` shows them in.
"""

# ruff: noqa: I001, F401
from __future__ import annotations

from hearth.cli.common import app
from hearth.cli import start  # version, init, doctor, models
from hearth.cli import running  # run, demo, watch, testmail, tick, mail
from hearth.cli import household  # mode, setup, sandbox, brief, reset, inspect
from hearth.cli import decisions  # questions, approvals, kill, resume, rules, autonomy, digest
from hearth.cli import audit  # replay, audit verify
from hearth.cli import monitor  # dashboard, traps

__all__ = ["app"]
