"""What every tool handler gets: the services, the household, the ledger, the portals,
and helpers to read the run's validated analysis."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any

from hearth.connectors.mail import Mailer
from hearth.household import Household
from hearth.ledger import Ledger
from hearth.tools.base import ToolError
from hearth.tools.portal import Endpoints

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext
    from hearth.runtime.services import Services


@dataclass
class ToolEnv:
    services: Services
    household: Household
    ledger: Ledger
    endpoints: Endpoints
    today: Callable[[], date]
    mailer: Mailer | None = None
    real: bool = False
    hearth: Any = None  # set by Hearth, for the follow-up tools


def analysis_of(ctx: RunContext, kind: type) -> Any:
    a = ctx.artifacts.get("analysis")
    if not isinstance(a, kind):
        raise ToolError(f"this tool does not apply to a {ctx.artifacts.get('doc_type')} document")
    return a


def account_of(analysis: Any) -> Any:
    if getattr(analysis, "account", None) is None:
        raise ToolError("this document does not belong to one of the household's accounts")
    return analysis.account


def doc_sha(ctx: RunContext) -> str:
    return ctx.artifacts.get("doc", {}).get("sha256", "")
