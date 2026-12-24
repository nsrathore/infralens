"""Token prices from eval/prices.yaml, and the error that stops a run at its --max-usd."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import yaml

from .catalog import REPO_ROOT

PRICES_FILE = REPO_ROOT / "eval" / "prices.yaml"
_FIELDS = ("input", "cache_write_5m", "cache_read", "output")


class PriceError(ValueError):
    """The model has no complete entry in the price file."""


class BudgetExceeded(Exception):
    """The run's --max-usd was reached during an investigation. Carries the partial transcript."""

    def __init__(self, spent_usd: float, budget_usd: float, transcript: Any = None):
        super().__init__(f"spent ${spent_usd:.4f} of the ${budget_usd:.4f} left in --max-usd")
        self.spent_usd, self.transcript = spent_usd, transcript


@dataclass(frozen=True)
class Price:
    model: str
    checked: str
    input: float
    cache_write_5m: float
    cache_read: float
    output: float

    def cost(self, *, input_tokens: int, cache_write_tokens: int, cache_read_tokens: int, output_tokens: int) -> float:
        per_million = (
            input_tokens * self.input
            + cache_write_tokens * self.cache_write_5m
            + cache_read_tokens * self.cache_read
            + output_tokens * self.output
        )
        return per_million / 1_000_000


def price_for(model: str, path=PRICES_FILE, *, batch: bool = False) -> Price:
    """Standard prices, or with batch=True the Message Batches prices (a separate table, never derived)."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    table = "batch_models" if batch else "models"
    entry = (data.get(table) or {}).get(model)
    if not entry or any(not isinstance(entry.get(f), int | float) for f in _FIELDS):
        kind = "batch price" if batch else "price"
        raise PriceError(f"{path.name} has no complete {kind} for {model}; add it (and the date you checked it).")
    return Price(model, str(data["checked"]), *(float(entry[f]) for f in _FIELDS))
