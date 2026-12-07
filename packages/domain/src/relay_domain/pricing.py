"""A versioned price catalog. A running job keeps the catalog version it was admitted under."""

from datetime import date
from typing import Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.money import Usd

TOKENS_PER_UNIT = 1_000_000


class Rates(Contract):
    """Prices in USD per million tokens."""

    input: Usd
    output: Usd
    cache_write_5m: Usd
    cache_write_1h: Usd | None = None
    cache_read: Usd


class PriceTier(Contract):
    """Rates for a whole request whose prompt is at most `max_prompt_tokens` long."""

    max_prompt_tokens: int | None = Field(default=None, ge=1)
    rates: Rates


class ModelPrice(Contract):
    model: str = Field(min_length=1)
    context_tokens: int = Field(ge=1)
    max_output_tokens: int = Field(ge=1)
    efforts: tuple[str, ...] = ()
    tiers: tuple[PriceTier, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _tiers_ascend(self) -> Self:
        *bounded, last = self.tiers
        if last.max_prompt_tokens is not None:
            raise ValueError(f"{self.model}: the last tier has no prompt limit")
        limits = [tier.max_prompt_tokens for tier in bounded]
        if any(limit is None for limit in limits) or limits != sorted(set(limits), key=_key):
            raise ValueError(f"{self.model}: tiers ascend by prompt limit without repeats")
        return self

    def tier(self, prompt_tokens: int) -> PriceTier:
        for tier in self.tiers:
            if tier.max_prompt_tokens is None or prompt_tokens <= tier.max_prompt_tokens:
                return tier
        raise AssertionError("the last tier is unbounded")


def _key(limit: int | None) -> int:
    return limit or 0


class UnknownModelError(Exception):
    pass


class PriceCatalog(Contract):
    version: str = Field(min_length=1)
    effective: date
    provider_endpoint: str = Field(min_length=1)
    models: tuple[ModelPrice, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        names = [price.model for price in self.models]
        if len(set(names)) != len(names):
            raise ValueError("a model is priced twice")
        return self

    def price(self, model: str) -> ModelPrice:
        for price in self.models:
            if price.model == model:
                return price
        raise UnknownModelError(f"{model} is not in price catalog {self.version}")
