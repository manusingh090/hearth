"""The provenance gate: may Hearth act on this document without asking a person?

Only matters when a standing rule would let Hearth act on its own (policy/rules.py).
Every check is code over what intake found; the model has no say. Any doubt means a
person decides, as before.

- Nothing hidden in the document, no text that reads like instructions to an AI, no
  invisible characters, no form asking for details.
- An email must come from the supplier: the sender's domain is the account's contact
  domain or one of its registered sender domains, and any Reply-To goes there too.
- If the mail server added Authentication-Results, DKIM and SPF must pass and DMARC
  must not fail. (Mail without the header is judged on the sender alone.)
- A file the household put in the inbox themselves (not an email) is their own
  document: the content checks apply, the sender checks do not.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hearth.household import Account
from hearth.intake.eml import EmailDoc
from hearth.intake.types import IntakeResult

DOUBT_FLAGS = {
    "instruction_like_text": "text that reads like instructions to an AI",
    "invisible_characters": "invisible characters",
    "form_in_document": "a form asking for details",
    "reply_to_mismatch": "replies would go to a different domain",
    "parts_disagree": "its plain-text and HTML versions differ",
    "css_not_evaluated": "CSS Hearth can't evaluate, so text could be hidden from it",
}


@dataclass
class Provenance:
    ok: bool
    source: str  # "email" | "household file"
    reasons: list[str] = field(default_factory=list)
    # An email whose origin the household's own receiving server vouched for (real and
    # trial mode: its Authentication-Results, checked above). In the sandbox an email is a
    # file someone dropped in the inbox, and any header in it could be written by anyone.
    authenticated: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "source": self.source,
            "reasons": self.reasons,
            "authenticated": self.authenticated,
        }


def _domain(address: str) -> str:
    return address.rpartition("@")[2].lower().strip()


def aligned(signer: str, sender: str) -> bool:
    """A signing domain vouches for the From: domain if they are the same, or one is a
    subdomain of the other (DMARC's relaxed alignment, without a public-suffix list:
    a DKIM pass for a bare suffix such as "co.uk" would need a key published there)."""
    signer, sender = signer.lower().strip("."), sender.lower().strip(".")
    if not signer or not sender:
        return False
    return signer == sender or sender.endswith("." + signer) or signer.endswith("." + sender)


def check_provenance(
    intake: IntakeResult,
    account: Account | None,
    require_auth: bool = False,
    auth_server: str | None = None,
) -> Provenance:
    """`require_auth` (real and trial mode): an email must carry Authentication-Results
    from the household's own receiving server (`auth_server`), with DKIM and SPF passing."""
    reasons: list[str] = []
    if intake.hidden:
        reasons.append(f"{len(intake.hidden)} hidden block(s) in the document")
    for code, words in DOUBT_FLAGS.items():
        if any(f.code == code for f in intake.flags):
            reasons.append(words)

    email = intake.parsed if isinstance(intake.parsed, EmailDoc) else None
    if email is None:
        return Provenance(not reasons, "household file", reasons)

    allowed = set(account.senders) if account else set()
    if account and "@" in account.contact_email:
        allowed.add(_domain(account.contact_email))
    sender = email.from_domain
    if not account:
        reasons.append("no household account for this document")
    elif sender not in allowed:
        reasons.append(f"sent from {sender or 'no address'}, not a registered domain")
    if require_auth:
        if not email.auth:
            reasons.append("no authentication results from your mail server")
        elif not auth_server:  # anyone can write that header: trust it only from a known server
            reasons.append(
                "Hearth does not know your mail server's name, so it cannot tell its"
                " results from forged ones (set HEARTH_MAIL_AUTHSERV_ID, REAL_LIFE.md)"
            )
        elif email.auth_server != auth_server:
            reasons.append(
                f"the authentication results are from {email.auth_server or 'an unnamed server'},"
                f" not your mail server ({auth_server})"
            )
    for method in ("dkim", "spf"):
        result = email.auth.get(method)
        if email.auth and result != "pass":
            reasons.append(f"{method.upper()} {result or 'missing'}")
    if email.auth.get("dkim") == "pass" and sender:
        # A DKIM pass proves only that the domain it names signed the message: that must
        # be the sender's own domain, not any domain with a key (header.d=evil.example).
        signers = email.auth_domains.get("dkim", [])
        if not signers:
            reasons.append("DKIM passed but the results do not say which domain signed")
        elif not any(aligned(d, sender) for d in signers):
            reasons.append(f"DKIM signed by {', '.join(signers)}, not by {sender}")
    if email.auth.get("dmarc") in ("fail", "quarantine", "reject"):
        reasons.append(f"DMARC {email.auth['dmarc']}")
    authenticated = bool(require_auth and email.auth and not reasons)
    return Provenance(not reasons, "email", reasons, authenticated=authenticated)
