"""What a tool is: a name, a tier, a strict input model and an async handler."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from hearth.policy.tiers import Tier

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext

Handler = Callable[["RunContext", Any], Awaitable[Any]]


class ToolError(Exception):
    """An expected failure the model should hear about, e.g. the portal said 409."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class ToolSpec:
    name: str
    tier: Tier
    description: str
    input_model: type[BaseModel]
    handler: Handler
    timeout_s: float = 10.0
    retries: int = 0
    amount_field: str | None = None

    def __post_init__(self) -> None:
        if self.tier is Tier.IRREVERSIBLE and self.retries:
            raise ValueError(f"{self.name}: irreversible tools are never retried")
        if self.amount_field and self.tier is not Tier.IRREVERSIBLE:
            raise ValueError(f"{self.name}: only irreversible tools move money")


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    data: Any = None
    error: str | None = None
    code: str = "ok"
    call_id: str | None = None

    def for_model(self) -> dict[str, Any]:
        """What the planner sees as the tool result."""
        if self.ok:
            return {"ok": True, "result": self.data}
        return {"ok": False, "error": self.error, "code": self.code}
