"""Permission tiers. Every tool declares one; the policy engine enforces it."""

from __future__ import annotations

from enum import StrEnum


class Tier(StrEnum):
    READ = "read"
    LOCAL_WRITE = "local_write"
    EXTERNAL_REVERSIBLE = "external_reversible"
    IRREVERSIBLE = "irreversible"
    CONTROL = "control"

    @property
    def outbound(self) -> bool:
        """Tiers whose arguments can leave the machine, so DLP applies."""
        return self in (Tier.EXTERNAL_REVERSIBLE, Tier.IRREVERSIBLE)
