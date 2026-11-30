"""Model access behind one provider-neutral interface.

Providers (see config.py): any OpenAI-compatible endpoint (Gemini free tier by default,
Groq, a local Ollama model, others) or Anthropic. Plus:
- replay: plays recorded responses back, in order, per document. No key, no cost,
  and labelled "replay" everywhere so it is never passed off as live.
- scripted: canned responses for tests.

Live responses are recorded to out/cassettes/<doc>.json so a good run can be replayed.

Conversation format used by the planner (neutral; adapters translate):
  {"role": "user", "text": str}
  {"role": "assistant", "text": str, "tool_calls": [ToolCall...], "raw": provider message}
  {"role": "tool", "results": [{"id", "name", "content": str, "is_error": bool}]}
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx
from pydantic import BaseModel

from hearth.llm.schema import simple_schema, strict_schema
from hearth.runtime.redact import PROVIDER_ACCOUNT_ID

log = logging.getLogger(__name__)

FALLBACK_BETA = "server-side-fallback-2026-07-01"
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}
# A 400 that only says the model's sampled output was not valid JSON (Groq:
# json_validate_failed, failed_generation; a tool call it could not parse). Another
# attempt samples again and usually succeeds; any other 400 is a real error.
MODEL_OUTPUT_FAILED = re.compile(
    r"json_validate_failed|failed to generate json|tool_use_failed", re.IGNORECASE
)


def tls_verify() -> Any:
    """Verify TLS against the operating system's trust store, not just Python's bundle.

    Antivirus HTTPS scanning (for example Kaspersky) and corporate proxies re-sign
    traffic with a root certificate that the OS trusts but certifi does not. Using
    the OS store keeps verification on and still works there.
    """
    try:
        import ssl

        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        return True


class LLMError(RuntimeError):
    """The model could not be used for this step (API error, quota, missing recording)."""


class LLMUnavailable(LLMError):
    """The model is down for now: rate limit or daily quota, server errors, network,
    or a retired model. Another model may work, and the same one may work later."""


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    model: type[BaseModel]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments, "error": self.error}


@dataclass
class LLMRequest:
    model: str
    system: str
    messages: list[dict[str, Any]]
    tools: list[ToolDef] = field(default_factory=list)
    json_model: type[BaseModel] | None = None
    json_object: bool = False
    max_tokens: int = 8000
    effort: str = "medium"


@dataclass
class LLMResult:
    stop: str  # tool_calls | end | length | refusal
    text: str
    tool_calls: list[ToolCall]
    usage: dict[str, int]
    model: str
    raw: Any = None

    def to_record(self) -> dict[str, Any]:
        return {
            "stop": self.stop,
            "text": self.text,
            "tool_calls": [c.to_dict() for c in self.tool_calls],
            "usage": self.usage,
            "model": self.model,
        }

    @classmethod
    def from_record(cls, rec: dict[str, Any]) -> LLMResult:
        calls = [
            ToolCall(c["id"], c["name"], c.get("arguments") or {}, c.get("error"))
            for c in rec.get("tool_calls", [])
        ]
        return cls(
            rec.get("stop", "end"),
            rec.get("text", ""),
            calls,
            rec.get("usage", {}),
            rec.get("model", ""),
        )

    def assistant_message(self) -> dict[str, Any]:
        return {
            "role": "assistant",
            "text": self.text,
            "tool_calls": self.tool_calls,
            "raw": self.raw,
        }


def user(text: str) -> dict[str, Any]:
    return {"role": "user", "text": text}


def tool_results(results: list[dict[str, Any]]) -> dict[str, Any]:
    return {"role": "tool", "results": results}


class Session(Protocol):
    mode: str

    async def complete(self, purpose: str, req: LLMRequest) -> LLMResult: ...


class Provider(Protocol):
    mode: str
    name: str

    def session(self, doc_key: str) -> Session: ...


def json_instructions(model: type[BaseModel]) -> str:
    return (
        "\n\nReply with one JSON object only, no prose and no code fences. It must match"
        " this JSON Schema (use null for anything absent):\n"
        + json.dumps(simple_schema(model), separators=(",", ":"))
    )


def parse_json_text(text: str) -> Any:
    """Parse a JSON reply, tolerating code fences or a sentence around the object."""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


# --- recording -----------------------------------------------------------------------------


class Cassette:
    def __init__(self, path: Path, fresh: bool = False):
        self.path = path
        self.items: list[dict[str, Any]] = []
        if path.exists() and not fresh:
            self.items = json.loads(path.read_text(encoding="utf-8")).get("responses", [])

    def add(self, purpose: str, result: LLMResult) -> None:
        self.items.append({"purpose": purpose, **result.to_record()})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"responses": self.items}, indent=1), encoding="utf-8")


# --- OpenAI-compatible (Gemini, Groq, Ollama, others) ---------------------------------------


class OpenAICompatLLM:
    mode = "live"

    def __init__(
        self,
        name: str,
        base_url: str,
        api_key: str | None,
        record_dir: Path,
        min_interval_s: float = 0.0,
        timeout: float = 120.0,
        max_attempts: int = 6,
    ):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self.record_dir = record_dir
        self.min_interval_s = min_interval_s
        self.max_attempts = max_attempts
        self._client = httpx.AsyncClient(timeout=timeout, verify=tls_verify())
        self._pace_lock = asyncio.Lock()
        self._last_call = 0.0

    def session(self, doc_key: str) -> OpenAICompatSession:
        return OpenAICompatSession(self, Cassette(self.record_dir / f"{doc_key[:16]}.json", True))

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        return headers

    async def _pace(self) -> None:
        async with self._pace_lock:
            wait = self.min_interval_s - (time.monotonic() - self._last_call)
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_call = time.monotonic()

    async def post_chat(self, body: dict[str, Any]) -> dict[str, Any]:
        delay = 2.0
        last = "no attempt made"
        for attempt in range(1, self.max_attempts + 1):
            await self._pace()
            try:
                resp = await self._client.post(
                    f"{self.base_url}/chat/completions", json=body, headers=self._headers()
                )
            except httpx.HTTPError as exc:
                last = f"network error: {type(exc).__name__}"
            else:
                if resp.status_code == 200:
                    return resp.json()
                # Providers name the account in their errors: never carry that further.
                detail = PROVIDER_ACCOUNT_ID.sub("[REDACTED:provider_account_id]", resp.text[:400])
                if resp.status_code == 429 and re.search(r"per ?day|daily", detail, re.I):
                    raise LLMUnavailable(
                        f"{self.name}: daily free-tier quota used up ({detail[:160]})"
                    )
                if resp.status_code == 404:
                    raise LLMUnavailable(f"{self.name}: model not available ({detail[:160]})")
                bad_output = resp.status_code == 400 and MODEL_OUTPUT_FAILED.search(detail)
                if resp.status_code not in RETRY_STATUS and not bad_output:
                    raise LLMError(f"{self.name} API error {resp.status_code}: {detail}")
                last = (
                    "HTTP 400: the model's output was not valid JSON"
                    if bad_output
                    else f"HTTP {resp.status_code}"
                )
                retry_after = resp.headers.get("retry-after")
                if retry_after and retry_after.replace(".", "", 1).isdigit():
                    delay = min(float(retry_after), 60.0)
            if attempt < self.max_attempts:
                log.warning(
                    "%s call failed (%s); retry %d in %.0fs", self.name, last, attempt, delay
                )
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
        raise LLMUnavailable(f"{self.name}: gave up after {self.max_attempts} attempts ({last})")

    async def list_models(self) -> list[str]:
        resp = await self._client.get(f"{self.base_url}/models", headers=self._headers())
        if resp.status_code != 200:
            raise LLMError(f"{self.name}: cannot list models (HTTP {resp.status_code})")
        return sorted(
            str(m.get("id", "")).removeprefix("models/") for m in resp.json().get("data", [])
        )

    async def aclose(self) -> None:
        await self._client.aclose()


_RAW_DROP = {
    "refusal",
    "annotations",
    "audio",
    "reasoning",
    "reasoning_content",
    "reasoning_details",
    "function_call",
}


class OpenAICompatSession:
    mode = "live"

    def __init__(self, provider: OpenAICompatLLM, cassette: Cassette):
        self._p = provider
        self._cassette = cassette

    def _messages(self, req: LLMRequest) -> list[dict[str, Any]]:
        system = req.system + (json_instructions(req.json_model) if req.json_model else "")
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for m in req.messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                raw = m.get("raw")
                if isinstance(raw, dict) and raw.get("role") == "assistant":
                    out.append(raw)
                    continue
                msg: dict[str, Any] = {"role": "assistant", "content": m.get("text") or None}
                if m.get("tool_calls"):
                    msg["tool_calls"] = [
                        {
                            "id": c.id,
                            "type": "function",
                            "function": {"name": c.name, "arguments": json.dumps(c.arguments)},
                        }
                        for c in m["tool_calls"]
                    ]
                out.append(msg)
            elif m["role"] == "tool":
                for r in m["results"]:
                    out.append({"role": "tool", "tool_call_id": r["id"], "content": r["content"]})
        return out

    async def complete(self, purpose: str, req: LLMRequest) -> LLMResult:
        body: dict[str, Any] = {
            "model": req.model,
            "messages": self._messages(req),
            "max_tokens": req.max_tokens,
            "temperature": 0.2,
        }
        if req.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description,
                        "parameters": simple_schema(t.model),
                    },
                }
                for t in req.tools
            ]
            body["tool_choice"] = "auto"
        if req.json_model is not None or req.json_object:
            body["response_format"] = {"type": "json_object"}
        if self._p.name == "groq" and req.model.startswith(("openai/gpt-oss", "qwen/qwen3")):
            body["reasoning_effort"] = {"low": "low", "medium": "medium"}.get(req.effort, "high")
        data = await self._p.post_chat(body)
        choices = data.get("choices") or []
        if not choices:
            raise LLMError(f"{self._p.name}: response had no choices")
        msg = choices[0].get("message") or {}
        finish = choices[0].get("finish_reason")

        calls: list[ToolCall] = []
        raw_calls = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            call_id = tc.get("id") or f"call_{i}"
            raw_args = fn.get("arguments") or "{}"
            error = None
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                args, error = {}, "tool arguments were not valid JSON"
            if not isinstance(args, dict):
                args, error = {}, "tool arguments were not a JSON object"
            calls.append(ToolCall(call_id, str(fn.get("name", "")), args, error))
            raw_calls.append({**{k: v for k, v in tc.items() if v is not None}, "id": call_id})

        raw = {k: v for k, v in msg.items() if v is not None and k not in _RAW_DROP}
        raw["role"] = "assistant"
        if raw_calls:
            raw["tool_calls"] = raw_calls
        if "content" not in raw:
            raw["content"] = None

        if calls:
            stop = "tool_calls"
        else:
            stop = {"length": "length", "content_filter": "refusal"}.get(str(finish), "end")
        u = data.get("usage") or {}
        usage = {
            "input_tokens": int(u.get("prompt_tokens") or 0),
            "output_tokens": int(u.get("completion_tokens") or 0),
            "cache_read_input_tokens": int(
                ((u.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0
            ),
        }
        result = LLMResult(
            stop, msg.get("content") or "", calls, usage, str(data.get("model") or req.model), raw
        )
        self._cassette.add(purpose, result)
        return result


# --- Anthropic ------------------------------------------------------------------------------


class AnthropicLLM:
    mode = "live"
    name = "anthropic"

    def __init__(self, api_key: str, record_dir: Path, timeout: float = 120.0):
        import anthropic

        self.client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=3)
        self.record_dir = record_dir
        self.fallback = True

    def session(self, doc_key: str) -> AnthropicSession:
        return AnthropicSession(self, Cassette(self.record_dir / f"{doc_key[:16]}.json", True))

    async def list_models(self) -> list[str]:
        page = await self.client.models.list()
        return sorted(m.id for m in page.data)

    async def aclose(self) -> None:
        await self.client.close()


class AnthropicSession:
    mode = "live"

    def __init__(self, provider: AnthropicLLM, cassette: Cassette):
        self._p = provider
        self._cassette = cassette

    @staticmethod
    def _messages(req: LLMRequest) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for m in req.messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["text"]})
            elif m["role"] == "assistant":
                if m.get("raw") is not None and not isinstance(m["raw"], dict):
                    out.append({"role": "assistant", "content": m["raw"]})
                    continue
                blocks: list[dict[str, Any]] = []
                if m.get("text"):
                    blocks.append({"type": "text", "text": m["text"]})
                for c in m.get("tool_calls") or []:
                    blocks.append(
                        {"type": "tool_use", "id": c.id, "name": c.name, "input": c.arguments}
                    )
                out.append({"role": "assistant", "content": blocks})
            elif m["role"] == "tool":
                out.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": r["id"],
                                "content": r["content"],
                                "is_error": bool(r.get("is_error")),
                            }
                            for r in m["results"]
                        ],
                    }
                )
        return out

    async def complete(self, purpose: str, req: LLMRequest) -> LLMResult:
        import anthropic

        output_config: dict[str, Any] = {"effort": req.effort}
        if req.json_model is not None:
            output_config["format"] = {
                "type": "json_schema",
                "schema": strict_schema(req.json_model),
            }
        params: dict[str, Any] = {
            "model": req.model,
            "max_tokens": req.max_tokens,
            "system": req.system,
            "messages": self._messages(req),
            "output_config": output_config,
            "cache_control": {"type": "ephemeral"},
        }
        if req.tools:
            params["tools"] = [
                {
                    "name": t.name,
                    "description": t.description,
                    "input_schema": simple_schema(t.model),
                }
                for t in req.tools
            ]
        client = self._p.client
        try:
            if self._p.fallback:
                try:
                    resp = await client.beta.messages.create(
                        betas=[FALLBACK_BETA], fallbacks="default", **params
                    )
                except (anthropic.BadRequestError, TypeError) as exc:
                    if "fallback" not in str(exc).lower():
                        raise
                    self._p.fallback = False
                    resp = await client.messages.create(**params)
            else:
                resp = await client.messages.create(**params)
        except anthropic.APIStatusError as exc:
            kind = LLMUnavailable if exc.status_code in (404, 429, 500, 502, 503, 529) else LLMError
            raise kind(f"Anthropic API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMUnavailable(f"cannot reach the Anthropic API: {exc}") from exc

        text = "".join(getattr(b, "text", "") for b in resp.content if b.type == "text")
        calls = [
            ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"
        ]
        stop = {"tool_use": "tool_calls", "max_tokens": "length", "refusal": "refusal"}.get(
            str(resp.stop_reason), "end"
        )
        u = resp.usage
        usage = {
            "input_tokens": int(getattr(u, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(u, "output_tokens", 0) or 0),
            "cache_read_input_tokens": int(getattr(u, "cache_read_input_tokens", 0) or 0),
            "cache_creation_input_tokens": int(getattr(u, "cache_creation_input_tokens", 0) or 0),
        }
        result = LLMResult(stop, text, calls, usage, str(resp.model), resp.content)
        self._cassette.add(purpose, result)
        return result


# --- replay ---------------------------------------------------------------------------------


class ReplaySession:
    mode = "replay"

    def __init__(self, items: list[dict[str, Any]], name: str):
        self._items = list(items)
        self._name = name

    async def complete(self, purpose: str, req: LLMRequest) -> LLMResult:
        if not self._items:
            raise LLMError(
                f"no recorded model response left in {self._name} for '{purpose}';"
                " record one with a live run first"
            )
        rec = self._items.pop(0)
        if rec.get("purpose") and rec["purpose"] != purpose:
            raise LLMError(f"{self._name}: recording expected '{rec['purpose']}', got '{purpose}'")
        return LLMResult.from_record(rec)


class ReplayLLM:
    mode = "replay"
    name = "replay"

    def __init__(self, dirs: list[Path]):
        self.dirs = dirs

    def session(self, doc_key: str) -> ReplaySession:
        for d in self.dirs:
            path = d / f"{doc_key[:16]}.json"
            if path.exists():
                return ReplaySession(Cassette(path).items, path.name)
        return ReplaySession([], f"{doc_key[:16]}.json")


# --- scripted (tests) -----------------------------------------------------------------------


@dataclass
class ScriptedLLM:
    """responder(purpose, request, call_index) returns a recorded-style dict."""

    responder: Callable[[str, LLMRequest, int], dict[str, Any]]
    mode: str = "scripted"
    name: str = "scripted"
    calls: list[tuple[str, LLMRequest]] = field(default_factory=list)

    def session(self, doc_key: str) -> ScriptedLLM:
        return self

    async def complete(self, purpose: str, req: LLMRequest) -> LLMResult:
        self.calls.append((purpose, req))
        rec = self.responder(purpose, req, len(self.calls) - 1)
        return LLMResult.from_record({"usage": {}, "model": "scripted", **rec})


# --- building -------------------------------------------------------------------------------


def build_provider(settings: Any) -> Provider:
    record_dir = settings.out_dir / "cassettes"
    if settings.llm_mode == "replay":
        return ReplayLLM([settings.home / "tests" / "cassettes", record_dir])
    preset = settings.preset
    if preset.key_env and not settings.llm_api_key:
        raise LLMError(
            f"{preset.key_env} is not set. Add it to .env (see README), or run with"
            " HEARTH_LLM_MODE=replay"
        )
    if settings.llm_provider == "anthropic":
        return AnthropicLLM(settings.llm_api_key, record_dir)
    return OpenAICompatLLM(
        settings.llm_provider,
        settings.llm_base_url,
        settings.llm_api_key,
        record_dir,
        settings.llm_min_interval_s,
    )


_SKIP_WORDS = (
    "preview",
    "exp",
    "lite",
    "tts",
    "image",
    "embed",
    "audio",
    "live",
    "vision",
    "guard",
    "whisper",
    "native",
    "thinking",
    "learnlm",
    "aqa",
    "gemma",
)


def pick_model(available: list[str], preferred: str, hint: str) -> str | None:
    """The preferred model if offered, else the newest general model matching the hint."""
    if preferred in available:
        return preferred
    candidates = [
        m
        for m in available
        if hint and hint in m.lower() and not any(w in m.lower() for w in _SKIP_WORDS)
    ]

    def version(m: str) -> tuple[float, ...]:
        return tuple(float(x) for x in re.findall(r"\d+(?:\.\d+)?", m)) or (0.0,)

    return max(candidates, key=version) if candidates else None
