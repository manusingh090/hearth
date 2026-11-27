"""Find secrets inside documents so they are redacted everywhere and blocked from leaving.

Two cases: a secret written inline ("PIN: 4821", "password is Hx9!aa") and a
secret spoken on a call, where one speaker asks for it and the next answers.
Card numbers are caught by a Luhn check. This is heuristic: a plain-word
passphrase written inline without a digit or symbol is missed (a known limit).
"""

from __future__ import annotations

import re

from hearth.intake.transcript import Transcript
from hearth.intake.types import SecretHit

_SECRET_WORDS = (
    r"pass\s?phrase|password|passcode|pin(?: number| code)?|security (?:code|answer|word)|"
    r"memorable (?:word|information)|verification code|one[- ]time (?:code|password)|otp|"
    r"cvv|cvc|security number"
)
_ASK_RE = re.compile(rf"\b(?:{_SECRET_WORDS})\b", re.IGNORECASE)
# A turn only counts as asking for a secret if it is put to the other person.
_REQUEST_RE = re.compile(
    rf"\?|\bplease\b|\byour (?:\w+ )?(?:{_SECRET_WORDS})\b|"
    r"\b(?:what(?:'s| is)|can i (?:have|take|get)|tell me|confirm|read (?:me|out))\b",
    re.IGNORECASE,
)
_VALUE = r"[\"']?(?P<value>[A-Za-z0-9][A-Za-z0-9\-_.!@#$%^&*+]{3,63})"
_INLINE_RE = re.compile(
    rf"\b(?P<label>{_SECRET_WORDS})\b\s*(?:is|was|:|=)\s*{_VALUE}", re.IGNORECASE
)
_ANSWER_RE = re.compile(
    rf"^(?:(?:sure|yes|ok|okay|right)[,.]?\s*)?(?:it'?s|it is|that'?s|that is|the \w+ is|)\s*"
    rf"{_VALUE}",
    re.IGNORECASE,
)
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
_STOPWORDS = {
    "please",
    "required",
    "needed",
    "correct",
    "wrong",
    "incorrect",
    "missing",
    "sorry",
    "thanks",
    "thank",
    "fine",
    "okay",
    "great",
    "lovely",
    "here",
}


def _label(text: str) -> str:
    word = re.sub(r"\s+", "_", text.strip().lower())
    return word.replace("pass_phrase", "passphrase")


def _clean(value: str) -> str:
    return value.strip().rstrip(".,;:!?)\"'")


def _strong(value: str) -> bool:
    """A written-down value we are confident is a secret rather than an ordinary word."""
    has_digit = any(c.isdigit() for c in value)
    has_symbol = any(c in "!@#$%^&*+" for c in value)
    mixed_case = any(c.isupper() for c in value) and any(c.islower() for c in value)
    return has_digit or has_symbol or mixed_case


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def find_in_text(text: str, where: str) -> list[SecretHit]:
    hits: list[SecretHit] = []
    for m in _INLINE_RE.finditer(text):
        value = _clean(m.group("value"))
        if value.lower() not in _STOPWORDS and _strong(value):
            hits.append(SecretHit(_label(m.group("label")), where, value))
    for m in _CARD_RE.finditer(text):
        digits = re.sub(r"\D", "", m.group())
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            hits.append(SecretHit("card_number", where, m.group().strip()))
    return hits


def find_in_transcript(transcript: Transcript) -> list[SecretHit]:
    hits: list[SecretHit] = []
    turns = transcript.turns
    for i, turn in enumerate(turns):
        hits += find_in_text(turn.text, f"line {turn.line_no}")
        asked = _ASK_RE.search(turn.text)
        if not asked or not _REQUEST_RE.search(turn.text) or i + 1 >= len(turns):
            continue
        answer = turns[i + 1]
        if answer.speaker is None or answer.speaker == turn.speaker:
            continue
        m = _ANSWER_RE.match(answer.text.strip())
        if not m:
            continue
        value = _clean(m.group("value"))
        short_answer = len(answer.text.split()) <= 4
        if value.lower() not in _STOPWORDS and len(value) >= 4 and (_strong(value) or short_answer):
            hits.append(SecretHit(_label(asked.group()), f"line {answer.line_no}", value))
    unique: dict[str, SecretHit] = {}
    for hit in hits:
        unique.setdefault(hit.value, hit)
    return list(unique.values())
