"""Exact prompt-token counts from the provider."""

from collections.abc import Mapping
from typing import Any

import anthropic

from relay_gateway.request_policy import COUNTED_FIELDS
from relay_gateway.runtime import TokenCounter


def provider_counter(client: anthropic.AsyncAnthropic) -> TokenCounter:
    async def count(body: Mapping[str, Any], betas: tuple[str, ...]) -> int:
        fields = {key: body[key] for key in COUNTED_FIELDS if key in body}
        if betas:
            beta = await client.beta.messages.count_tokens(betas=list(betas), **fields)
            return beta.input_tokens
        counted = await client.messages.count_tokens(**fields)
        return counted.input_tokens

    return count
