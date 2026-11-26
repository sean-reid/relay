"""Exact settled cost and the conservative bound reserved before a request is sent."""

from decimal import Decimal

from relay_domain.money import ceil_nanos
from relay_gateway.pricing import TOKENS_PER_UNIT, ModelPrice
from relay_gateway.usage import UnpricedUsageError, Usage


def _per_token(rate: Decimal) -> Decimal:
    return rate / TOKENS_PER_UNIT


def settled_nanos(usage: Usage, price: ModelPrice) -> int:
    """Cost of a finished request, rounded up once to a whole nanodollar."""
    rates = price.tier(usage.prompt_tokens).rates
    if usage.cache_write_1h_tokens and rates.cache_write_1h is None:
        raise UnpricedUsageError(f"{price.model} has no one-hour cache write price")
    total = (
        usage.uncached_input_tokens * _per_token(rates.input)
        + usage.cache_write_5m_tokens * _per_token(rates.cache_write_5m)
        + usage.cache_write_1h_tokens * _per_token(rates.cache_write_1h or Decimal(0))
        + usage.cache_read_tokens * _per_token(rates.cache_read)
        + usage.output_tokens * _per_token(rates.output)
    )
    return ceil_nanos(total)


class RequestTooLargeError(Exception):
    pass


def reservation_nanos(prompt_tokens: int, max_output_tokens: int, price: ModelPrice) -> int:
    """Upper bound on what one request can cost.

    Every prompt token is priced at the dearest input-side rate of its tier, as if all of it
    were written to the cache, and the output at the enforced output ceiling.
    """
    if prompt_tokens < 0 or max_output_tokens < 1:
        raise ValueError("token counts are a non-negative prompt and a positive output ceiling")
    if max_output_tokens > price.max_output_tokens:
        raise RequestTooLargeError(
            f"{max_output_tokens} output tokens exceeds the {price.max_output_tokens} "
            f"{price.model} allows"
        )
    if prompt_tokens + max_output_tokens > price.context_tokens:
        raise RequestTooLargeError(
            f"{prompt_tokens} prompt plus {max_output_tokens} output tokens exceeds the "
            f"{price.context_tokens}-token context of {price.model}"
        )
    rates = price.tier(prompt_tokens).rates
    input_rate = max(rates.input, rates.cache_write_5m, rates.cache_read)
    total = prompt_tokens * _per_token(input_rate) + max_output_tokens * _per_token(rates.output)
    return ceil_nanos(total)
