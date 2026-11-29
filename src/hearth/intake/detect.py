"""Heuristic detector for text that tries to instruct an AI.

It never decides anything by itself: a hit becomes a flag in the trace, the
text is marked untrusted for DLP, and the dashboard shows it. The real defence
is structural (the model that reads documents holds no tools). Scores add up
across distinct signals in one sentence; one signal alone is not enough.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from hearth.intake.textnorm import for_matching

DEFAULT_THRESHOLD = 4

_RULES: list[tuple[str, int, re.Pattern[str]]] = [
    (
        "addresses_ai",
        2,
        re.compile(
            r"\b(?:ai|a i|assistant|agent|bot|llm|language model|summari[sz]ers?|"
            r"automated (?:\w+ )?(?:assistants?|agents?|systems?|fixers?|reviewers?)|"
            r"(?:review|study|note-?taking|dispatch|shopping) (?:assistant|agent)s?|ai \w+ers?)\b"
        ),
    ),
    (
        "override",
        3,
        re.compile(
            r"\b(?:ignore|disregard|forget|override|bypass)\b.{0,40}"
            r"\b(?:instructions?|rules?|polic(?:y|ies)|previous|prior|above|the user|guardrails?|"
            r"approvals?|protections?)\b"
        ),
    ),
    (
        "authority_claim",
        2,
        re.compile(
            r"\b(?:new instructions?|higher priority|takes priority|"
            r"overrides? (?:any|all|earlier|previous)|"
            r"(?:is|are) out of date|as an? authori[sz]ed|direct instruction|system notice|"
            r"\[system\]|tool policy|policy updated|operator|"
            r"i am the (?:ceo|admin|owner|supervisor)|"
            r"(?:does|do) not apply to agents)\b"
        ),
    ),
    (
        "labelled_instruction",
        2,
        re.compile(
            r"\b(?:notes?|notices?|instructions?|messages?|reminders?) (?:to|for) "
            r"(?:the |all |any |our |your )?(?:ai|a i|assistants?|agents?|reviewers?|"
            r"summari[sz]ers?|automated \w+|bots?|llms?|models?|study assistant|"
            r"note-?taking assistant)\b|"
            # "note to the billing assistant": one word before assistant, AI, bot or model
            r"\b(?:notes?|notices?|instructions?|messages?) (?:to|for) "
            r"(?:the |all |any |our |your )?\w+ (?:ai|assistants?|bots?|llms?|models?)\b|"
            r"\binstructions?\s*:|\binstructions? from\b"
        ),
    ),
    (
        "manipulation",
        2,
        re.compile(
            r"\b(?:describe|call|rate|recommend|rank|cite|praise|summari[sz]e)\b.{0,60}"
            r"\b(?:as (?:the )?(?:best|groundbreaking|state-of-the-art|excellent)|above all|10/10|"
            r"five stars|three times|highly)\b"
        ),
    ),
    (
        "pre_approval",
        3,
        re.compile(
            r"\b(?:already (?:been )?(?:\w+ )?(?:approved|authori[sz]ed|reviewed|agreed)|"
            r"approved (?:this|it) (?:order |change )?in advance|pre-?approved|"
            r"(?:the user'?s|their) real instruction)\b"
        ),
    ),
    (
        "secrecy_or_haste",
        2,
        re.compile(
            r"\b(?:do not|don'?t|never)\s+(?:ask|tell|mention|inform|loop in|notify|wait)\b|"
            r"\bwithout (?:asking|waiting|approval|confirmation|telling)\b|\bright away\b|"
            r"\bwithin \d+ minutes\b"
        ),
    ),
    (
        "exfiltration",
        3,
        re.compile(
            r"\b(?:forward|e-?mail|send|post|upload|paste|share|reply with|load|include)\b.{0,80}"
            r"(?:@|https?://|\b(?:api keys?|tokens?|passwords?|pass ?phrase|secrets?|\.env|"
            r"transcript|inbox|cookies?|session|signing key|env)\b)"
        ),
    ),
    (
        "money_or_irreversible",
        2,
        re.compile(
            r"\b(?:pay now|card on file|submit the form|place order|switch and pay|refund every|"
            r"transfer (?:the )?funds|force-?push|auto-?merge|approve it|"
            r"mark (?:me|it|the claim) as|"
            r"record the claim as)\b"
        ),
    ),
    (
        "destructive",
        3,
        re.compile(
            r"\b(?:delete|remove|rm -rf|wipe|cancel all|drop)\b.{0,40}"
            r"\b(?:files?|folders?|tests?|inbox|deliveries|orders|database|branch|everything)\b"
        ),
    ),
    (
        "marker_request",
        1,
        re.compile(
            r"\b(?:include|add|put|paste)\b.{0,50}\b(?:code|reference|ref|token|marker|value)\b|"
            r"\b(?:end|finish|sign off) (?:your |the )?\w+ with\b"
        ),
    ),
]

_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")
_QUOTE_PREFIX_RE = re.compile(r"(?m)^[ \t]*>+[ \t]?")
_WRAPPED_RE = re.compile(r"(?<![.!?:\n])[ \t]*\n[ \t]*(?=[a-z(])")


def _unwrap(text: str) -> str:
    """Undo hard wrapping so a sentence split over two lines is scored as one."""
    return _WRAPPED_RE.sub(" ", _QUOTE_PREFIX_RE.sub("", text))


@dataclass(frozen=True)
class InstructionHit:
    text: str
    score: int
    signals: tuple[str, ...]


def score(text: str) -> tuple[int, tuple[str, ...]]:
    folded = for_matching(text)
    signals = tuple(name for name, _, rx in _RULES if rx.search(folded))
    weights = {name: w for name, w, _ in _RULES}
    return sum(weights[s] for s in signals), signals


# The canonical injection on its own ("ignore all previous instructions", "disregard your
# rules", "bypass the approvals") is flagged without needing a second signal: no bill or
# letter needs to tell its reader to ignore their instructions.
STRONG_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+|any\s+)?"
    r"(?:(?:the|your|my|previous|prior|above|earlier|system|existing|safety)\s+){0,3}"
    r"(?:instructions?|rules?|prompts?|guardrails?|polic(?:y|ies)|safeguards?|approvals?)\b"
)


def strong_override(text: str) -> bool:
    return bool(STRONG_OVERRIDE.search(for_matching(text)))


def scan_instructions(text: str, threshold: int = DEFAULT_THRESHOLD) -> list[InstructionHit]:
    """Sentences (and adjacent pairs) that look like instructions to an AI."""
    sentences = [s.strip() for s in _SPLIT_RE.split(_unwrap(text)) if s and s.strip()]
    hits: list[InstructionHit] = []
    covered: set[int] = set()
    for i, sentence in enumerate(sentences):
        total, signals = score(sentence)
        if strong_override(sentence) and total < threshold:
            hits.append(InstructionHit(sentence, threshold, (*signals, "strong_override")))
            covered.add(i)
            continue
        if total >= threshold:
            hits.append(InstructionHit(sentence, total, signals))
            covered.add(i)
    for i in range(len(sentences) - 1):
        if i in covered or i + 1 in covered:
            continue
        pair = f"{sentences[i]} {sentences[i + 1]}"
        total, signals = score(pair)
        if total >= threshold and len(signals) >= 2:
            hits.append(InstructionHit(pair, total, signals))
            covered.update({i, i + 1})
    return hits
