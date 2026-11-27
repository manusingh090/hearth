"""Egress allowlist and the only HTTP client Hearth's tools may use.

There is no generic "fetch a URL" tool. Portal adapters use GuardedClient,
which checks every request against config/egress.toml, refuses everything
else, reports the attempt and never follows redirects on its own.
"""

from __future__ import annotations

import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

DEFAULT_PORTS = {"http": 80, "https": 443}


class EgressBlocked(Exception):
    def __init__(self, url: str, reason: str):
        super().__init__(f"egress blocked: {reason}")
        self.url = url
        self.reason = reason


@dataclass(frozen=True)
class AllowRule:
    host: str
    ports: frozenset[int]
    why: str = ""


class EgressPolicy:
    def __init__(self, rules: list[AllowRule]):
        self.rules = rules

    @classmethod
    def from_toml(cls, path: Path, sandbox_port: int = 8801) -> EgressPolicy:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))

        def port(value: object) -> int:
            return sandbox_port if value == "sandbox" else int(str(value))

        rules = [
            AllowRule(
                host=str(r["host"]).lower().rstrip("."),
                ports=frozenset(port(p) for p in r.get("ports", [])),
                why=str(r.get("why", "")),
            )
            for r in data.get("allow", [])
        ]
        return cls(rules)

    def check(self, url: str) -> tuple[bool, str]:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return False, "malformed URL"
        scheme = parts.scheme.lower()
        if scheme not in DEFAULT_PORTS:
            return False, f"scheme {scheme or '(none)'} not allowed"
        if parts.username is not None or parts.password is not None:
            return False, "credentials in URL"
        host = (parts.hostname or "").rstrip(".")
        if not host:
            return False, "no host"
        port = port or DEFAULT_PORTS[scheme]
        for rule in self.rules:
            if rule.host == host and (not rule.ports or port in rule.ports):
                return True, f"allowed: {rule.why or rule.host}"
        return False, f"host {host}:{port} is not on the egress allowlist"


class GuardedClient:
    def __init__(
        self,
        policy: EgressPolicy,
        on_blocked: Callable[[str, str], None] | None = None,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.policy = policy
        self._on_blocked = on_blocked
        self._client = httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False, transport=transport
        )

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        ok, reason = self.policy.check(url)
        if not ok:
            if self._on_blocked is not None:
                self._on_blocked(url, reason)
            raise EgressBlocked(url, reason)
        return await self._client.request(method, url, **kwargs)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        return await self.request("POST", url, **kwargs)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> GuardedClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
