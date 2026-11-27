"""Cost of model calls, from config/prices.toml (USD per million tokens)."""

from __future__ import annotations

import tomllib
from pathlib import Path


class PriceTable:
    def __init__(self, prices: dict[str, dict[str, float]]):
        self.prices = prices

    @classmethod
    def load(cls, path: Path) -> PriceTable:
        if not Path(path).exists():
            return cls({})
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        return cls(
            {k: {kk: float(vv) for kk, vv in v.items()} for k, v in data.get("models", {}).items()}
        )

    def cost_usd(self, model: str, usage: dict[str, int]) -> float:
        p = self.prices.get(model) or next(
            (v for k, v in self.prices.items() if model.startswith(k)), None
        )
        if p is None:
            return 0.0
        inp = p.get("input", 0.0)
        total = (
            usage.get("input_tokens", 0) * inp
            + usage.get("output_tokens", 0) * p.get("output", 0.0)
            + usage.get("cache_read_input_tokens", 0) * p.get("cache_read", inp * 0.1)
            + usage.get("cache_creation_input_tokens", 0) * inp * 1.25
        )
        return round(total / 1_000_000, 6)
