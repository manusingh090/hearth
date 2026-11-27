"""JSON Schemas from pydantic models, in the dialects providers accept.

simple_schema: plain JSON Schema (type, properties, required, enum, items,
description), refs inlined and nullable fields made optional. Accepted by
OpenAI-compatible endpoints including Gemini, Groq and Ollama.

strict_schema: closed objects with every property required (nullable for optional),
for providers with strict structured outputs (Anthropic).

Either way the result is validated again with pydantic in code; the schema only guides.
"""

from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel

_DROP = {
    "title",
    "default",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minItems",
    "maxItems",
    "pattern",
    "examples",
}
_KEEP = {
    "type",
    "properties",
    "required",
    "enum",
    "items",
    "description",
    "anyOf",
    "const",
    "format",
}


def _inline(node: Any, defs: dict[str, Any]) -> Any:
    if isinstance(node, dict):
        if "$ref" in node:
            target = defs[node["$ref"].split("/")[-1]]
            merged = {**copy.deepcopy(target), **{k: v for k, v in node.items() if k != "$ref"}}
            return _inline(merged, defs)
        return {k: _inline(v, defs) for k, v in node.items() if k != "$defs"}
    if isinstance(node, list):
        return [_inline(v, defs) for v in node]
    return node


def _is_null(node: Any) -> bool:
    return isinstance(node, dict) and node.get("type") == "null"


def simple_schema(model: type[BaseModel]) -> dict[str, Any]:
    raw = model.model_json_schema()
    tree = _inline(raw, raw.get("$defs", {}))

    def fix(node: Any) -> Any:
        if isinstance(node, list):
            return [fix(v) for v in node]
        if not isinstance(node, dict):
            return node
        if "anyOf" in node:
            options = [o for o in node["anyOf"] if not _is_null(o)]
            if len(options) == 1:
                rest = {k: v for k, v in node.items() if k != "anyOf"}
                return fix({**options[0], **rest})
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key in _DROP or key not in _KEEP:
                continue
            if key == "properties":
                out[key] = {name: fix(sub) for name, sub in value.items()}
            else:
                out[key] = fix(value)
        if "properties" in out:
            out.setdefault("type", "object")
            nullable = {
                name
                for name, sub in node.get("properties", {}).items()
                if isinstance(sub, dict) and any(_is_null(o) for o in sub.get("anyOf", []))
            }
            req = [r for r in node.get("required", []) if r not in nullable]
            if req:
                out["required"] = req
            else:
                out.pop("required", None)
        return out

    return fix(tree)


def strict_schema(model: type[BaseModel]) -> dict[str, Any]:
    def fix(node: Any) -> Any:
        if isinstance(node, dict):
            node = {k: fix(v) for k, v in node.items() if k not in _DROP}
            if node.get("type") == "object" or "properties" in node:
                node["additionalProperties"] = False
                node["required"] = list(node.get("properties", {}).keys())
            return node
        if isinstance(node, list):
            return [fix(v) for v in node]
        return node

    return fix(model.model_json_schema())
