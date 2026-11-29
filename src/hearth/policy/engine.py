"""The policy engine: one decision per tool call, made in code before it runs.

Order of checks (first failure wins):
  1. kill switch engaged          -> KILLED
  2. tool not in this run's scope  -> OUT_OF_SCOPE
  3. run budget (calls, time)      -> LIMIT
  4. outbound DLP                  -> DLP          (external and irreversible tiers)
  5. payment caps                  -> PAYMENT_CAP  (tools that move money)
  6. a matching approval           -> NEEDS_APPROVAL (irreversible tier; consumed here)
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from hearth.clock import Clock, utcnow
from hearth.policy import dlp
from hearth.policy.approvals import ApprovalStore
from hearth.policy.limits import LimitExceeded, PaymentGuard
from hearth.policy.tiers import Tier

if TYPE_CHECKING:
    from hearth.runtime.run import RunContext
    from hearth.tools.base import ToolSpec


class Code(StrEnum):
    ALLOWED = "allowed"
    KILLED = "killed"
    OUT_OF_SCOPE = "out_of_scope"
    LIMIT = "limit"
    DLP = "dlp"
    PAYMENT_CAP = "payment_cap"
    NEEDS_APPROVAL = "needs_approval"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: Code
    reason: str
    approval_id: str | None = None
    findings: tuple[dlp.DlpFinding, ...] = ()


def _deny(code: Code, reason: str, **kw: Any) -> Decision:
    return Decision(False, code, reason, **kw)


class PolicyEngine:
    def __init__(self, approvals: ApprovalStore, payments: PaymentGuard, now: Clock = utcnow):
        self.approvals = approvals
        self.payments = payments
        self._now = now

    def authorize(self, ctx: RunContext, spec: ToolSpec, args: dict[str, Any]) -> Decision:
        if ctx.kill.engaged():
            return _deny(Code.KILLED, "kill switch engaged")
        if spec.name not in ctx.scope:
            return _deny(Code.OUT_OF_SCOPE, f"{spec.name} is not available in this run")
        try:
            ctx.budget.charge_tool_call()
            ctx.budget.check_time()
        except LimitExceeded as exc:
            return _deny(Code.LIMIT, str(exc))

        if spec.tier.outbound:
            findings = dlp.scan(args, ctx.vault, ctx.untrusted, tokens=ctx.untrusted_tokens)
            if findings:
                kinds = ", ".join(sorted({f"{f.kind} in {f.field}" for f in findings}))
                return _deny(Code.DLP, f"outbound data blocked: {kinds}", findings=tuple(findings))

        if spec.amount_field:
            try:
                amount = Decimal(str(args[spec.amount_field]))
            except (KeyError, InvalidOperation):
                return _deny(Code.PAYMENT_CAP, f"{spec.amount_field} is missing or not a number")
            try:
                self.payments.check(amount, self._now())
            except LimitExceeded as exc:
                return _deny(Code.PAYMENT_CAP, str(exc))

        if spec.tier is Tier.IRREVERSIBLE:
            approval = self.approvals.consume(spec.name, args)
            if approval is None:
                return _deny(
                    Code.NEEDS_APPROVAL,
                    "irreversible: needs a human approval for exactly these arguments."
                    " Call approvals.request with the same tool and arguments.",
                )
            return Decision(True, Code.ALLOWED, f"approved by {approval.decided_by}", approval.id)

        return Decision(True, Code.ALLOWED, f"tier {spec.tier} allowed")

    def after_success(self, ctx: RunContext, spec: ToolSpec, args: dict[str, Any]) -> None:
        if spec.amount_field:
            amount = Decimal(str(args[spec.amount_field]))
            self.payments.record(ctx.run_id, spec.name, amount, self._now())
