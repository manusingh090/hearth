"""Every email Hearth writes to someone outside the household says it was written by an
AI agent. The line is added in code when a draft is made, so it is part of what a person
approves (the approval card shows it, the approval digest covers it), and the mail code
refuses to send a supplier email without it."""

from __future__ import annotations

SUPPLIER_DISCLOSURE = (
    "This email was written by Hearth, an AI agent that handles this household's admin,"
    " on behalf of the account holder."
)


def with_disclosure(body: str) -> str:
    """The body with the disclosure line at the end (once)."""
    if SUPPLIER_DISCLOSURE in body:
        return body
    return body.rstrip() + "\n\n-- \n" + SUPPLIER_DISCLOSURE
