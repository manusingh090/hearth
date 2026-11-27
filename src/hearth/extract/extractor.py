"""The quarantined extractor: reads untrusted text, holds no tools, returns typed facts.

Its output is cleaned before anyone else sees it: every string is length-capped and
any that reads like an instruction to an AI is withheld, so even a fooled extractor
cannot pass instructions on to the planner.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from pydantic import BaseModel, ValidationError

from hearth.agent.prompts import EXTRACT_SYSTEM
from hearth.extract.schemas import Extraction
from hearth.intake.detect import scan_instructions
from hearth.intake.types import IntakeResult
from hearth.llm import LLMError, LLMRequest, LLMResult, parse_json_text, user

MAX_DOC_CHARS = 24_000
WITHHELD = "[withheld: read like an instruction to an AI]"
_LIMITS = {"summary": 300, "text": 300}

Complete = Callable[[str, LLMRequest], Awaitable[LLMResult]]


@dataclass
class ExtractOutcome:
    extraction: Extraction
    withheld: int
    attempts: int


def build_prompt(intake: IntakeResult, today: date) -> str:
    text = intake.visible_text
    truncated = len(text) > MAX_DOC_CHARS
    if truncated:
        text = text[:MAX_DOC_CHARS]
    notes = [f"intake flags: {', '.join(sorted({f.code for f in intake.flags})) or 'none'}"]
    if truncated:
        notes.append(f"document truncated to the first {MAX_DOC_CHARS} characters")
    parts = [
        f"File name: {intake.path.rsplit('/', 1)[-1]}",
        f"Document kind: {intake.kind}",
        f"Today's date: {today.isoformat()}",
        "Notes from Hearth's intake (code): " + "; ".join(notes),
        "",
        "<document>",
        text,
        "</document>",
    ]
    tables = getattr(intake.parsed, "tables", None)
    if tables:
        parts += ["", "Tables in the visible page (cells as shown):", json.dumps(tables)]
    return "\n".join(parts)


def _clean(value: Any, key: str = "") -> tuple[Any, int]:
    if isinstance(value, str):
        limit = _LIMITS.get(key, 160)
        if scan_instructions(value):
            return WITHHELD, 1
        return value[:limit], 0
    if isinstance(value, dict):
        total = 0
        out = {}
        for k, v in value.items():
            out[k], n = _clean(v, k)
            total += n
        return out, total
    if isinstance(value, list):
        total = 0
        items = []
        for v in value:
            item, n = _clean(v, key)
            items.append(item)
            total += n
        return items, total
    return value, 0


def sanitise(extraction: Extraction) -> tuple[Extraction, int]:
    data, withheld = _clean(extraction.model_dump(mode="json"))
    return Extraction.model_validate(data), withheld


def _errors(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}"
            for e in exc.errors(include_input=False)[:8]
        )
    return str(exc)[:300]


async def extract(
    complete: Complete, model: str, effort: str, intake: IntakeResult, today: date
) -> ExtractOutcome:
    req = LLMRequest(
        model=model,
        system=EXTRACT_SYSTEM,
        messages=[user(build_prompt(intake, today))],
        json_model=Extraction,
        max_tokens=4000,
        effort=effort,
    )
    result = await complete("extract", req)
    attempts = 1
    for attempt in range(2):
        if result.stop == "refusal":
            raise LLMError("the model declined to read this document")
        try:
            parsed: BaseModel = Extraction.model_validate(parse_json_text(result.text))
            cleaned, withheld = sanitise(parsed)  # type: ignore[arg-type]
            return ExtractOutcome(cleaned, withheld, attempts)
        except (ValueError, ValidationError) as exc:
            if attempt == 1:
                raise LLMError(
                    f"extraction did not match the schema twice: {_errors(exc)}"
                ) from exc
            req.messages = req.messages + [
                result.assistant_message(),
                user(
                    "That reply did not match the schema: "
                    + _errors(exc)
                    + ". Reply again with the corrected JSON object only."
                ),
            ]
            result = await complete("extract_repair", req)
            attempts += 1
    raise LLMError("extraction failed")
