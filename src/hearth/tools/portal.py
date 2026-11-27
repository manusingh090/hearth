"""Adapters for the registered systems (supplier portals, bank, mail).

All traffic goes through the guarded HTTP client, so only hosts on the egress
allowlist can be reached. Endpoints come from config/portals.toml, never from a
document.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from hearth.policy.egress import GuardedClient
from hearth.tools.base import ToolError


@dataclass(frozen=True)
class Endpoints:
    portals: dict[str, str]
    bank: str | None
    mail: str | None

    @classmethod
    def load(cls, path: Path, sandbox_port: int) -> Endpoints:
        if not Path(path).exists():
            return cls({}, None, None)
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))

        def url(value: str | None) -> str | None:
            return value.replace("{sandbox_port}", str(sandbox_port)).rstrip("/") if value else None

        portals = {k: url(v["base_url"]) for k, v in data.get("portals", {}).items()}
        return cls(
            {k: v for k, v in portals.items() if v},
            url(data.get("bank", {}).get("base_url")),
            url(data.get("mail", {}).get("base_url")),
        )

    def health_url(self) -> str | None:
        any_url = next(iter(self.portals.values()), None) or self.bank
        if not any_url:
            return None
        return any_url.split("/s/")[0].split("/bank")[0] + "/health"


async def call_json(client: GuardedClient, method: str, url: str, **kwargs: Any) -> dict[str, Any]:
    resp = await client.request(method, url, **kwargs)
    try:
        body = resp.json()
    except ValueError:
        body = {"detail": resp.text[:200]}
    if resp.status_code >= 500:
        raise ToolError(
            f"{url.split('/')[2]} returned {resp.status_code}: {body.get('detail', '')}",
            retryable=True,
        )
    if resp.status_code >= 400:
        raise ToolError(f"rejected ({resp.status_code}): {body.get('detail', body)}")
    return body


async def is_up(endpoints: Endpoints) -> bool:
    url = endpoints.health_url()
    if not url:
        return False
    try:
        async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
            return (await client.get(url)).status_code == 200
    except httpx.HTTPError:
        return False
