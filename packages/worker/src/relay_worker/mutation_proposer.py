"""The model side of `relay-controller vet --mutate-reference`: one request to the provider per
task, with a spend limit and a time limit, and its cost settled from the usage it reports."""

import contextlib
import math
import os
from collections.abc import Iterator
from decimal import Decimal

import anthropic

from relay_controller.mutate_prompt import ProposalError, Proposer, Reply, SpendCapError
from relay_controller.vet_attack import CannotTryError
from relay_domain.catalog import load_catalog
from relay_domain.cost import RequestTooLargeError, reservation_nanos, settled_nanos
from relay_domain.money import from_nanos
from relay_domain.pricing import UnknownModelError
from relay_domain.usage import UnpricedUsageError, normalize
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_worker.models import Route
from relay_worker.run import RefusedError, refuse_unless_configured
from relay_worker.sdk_worker import RouteError

MAX_OUTPUT_TOKENS = 16_000
LEAST_OUTPUT_TOKENS = 1_024
CHARS_PER_TOKEN = 2
POLICY = "mutate-reference"


def _room(prompt_tokens: int, limit: Decimal, ceiling: int, model: str) -> int:
    """The most output tokens a request of this prompt may ask for and still be certain to cost
    no more than `limit`; zero when even the least would."""
    price = load_catalog().price(model)
    ask = min(ceiling, price.max_output_tokens)
    while ask >= LEAST_OUTPUT_TOKENS:
        if from_nanos(reservation_nanos(prompt_tokens, ask, price)) <= limit:
            return ask
        ask //= 2
    return 0


@contextlib.contextmanager
def proposer(model: str, api_base: str | None = None) -> Iterator[Proposer]:
    """A function that asks `model` once and reports what it said and what that cost, valid in
    the block. Raises CannotTryError unless the provider key is set, the endpoint is acceptable
    and the catalog prices `model`."""
    route = Route(model=model, effort="medium", max_output_tokens=MAX_OUTPUT_TOKENS, max_turns=1)
    try:
        refuse_unless_configured({POLICY: route}, api_base)
    except (RefusedError, RouteError) as error:
        raise CannotTryError(str(error)) from error
    client = anthropic.Anthropic(
        api_key=os.environ[PROVIDER_KEY_ENV], base_url=api_base, max_retries=1
    )

    def propose(system: str, prompt: str, *, limit_usd: Decimal, seconds: float) -> Reply:
        guess = math.ceil((len(system) + len(prompt)) / CHARS_PER_TOKEN)
        try:
            ask = _room(guess, limit_usd, MAX_OUTPUT_TOKENS, model)
        except RequestTooLargeError as error:
            raise ProposalError(str(error)) from error
        if not ask:
            raise SpendCapError(
                f"a request of about {guess} tokens may cost more than ${limit_usd}"
            )
        try:
            with client.messages.stream(
                model=model,
                max_tokens=ask,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                timeout=seconds,
            ) as stream:
                message = stream.get_final_message()
        except anthropic.APIError as error:
            raise ProposalError(f"the provider refused the request: {error}") from error
        try:
            usage = normalize(message.usage.model_dump())
            spent = from_nanos(settled_nanos(usage, load_catalog().price(model)))
        except (UnpricedUsageError, UnknownModelError) as error:
            raise ProposalError(f"the cost of the request cannot be told: {error}") from error
        text = "".join(block.text for block in message.content if block.type == "text")
        return Reply(text, spent)

    yield propose
