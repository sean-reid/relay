"""Admission of one sampling request against its attempt, its model, and its funds."""

from collections.abc import Mapping
from typing import Any

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.identifiers import Slug
from relay_gateway.cost import reservation_nanos, settled_nanos
from relay_gateway.ledger import Ledger, RequestRecord
from relay_gateway.pricing import PriceCatalog
from relay_gateway.usage import normalize


class AttemptBinding(Contract):
    """What an attempt credential is good for. Comes from the trusted launch record."""

    run_id: str = Field(min_length=1)
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    month: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}$")
    model: str = Field(min_length=1)
    max_output_tokens: int = Field(ge=1)

    @property
    def attempt_scope(self) -> str:
        return f"attempt:{self.run_id}/{self.task_id}/{self.attempt_id}"

    @property
    def scopes(self) -> tuple[str, ...]:
        return (
            f"month:{self.month}",
            f"run:{self.run_id}",
            f"task:{self.run_id}/{self.task_id}",
            self.attempt_scope,
        )


class RefusedError(Exception):
    """The request is not admitted. `reason` is a stable word for the audit record."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


class Settlement(Contract):
    record: RequestRecord
    requested_model: str
    response_model: str
    model_matches: bool


class Admitter:
    def __init__(self, ledger: Ledger, catalog: PriceCatalog) -> None:
        self._ledger = ledger
        self._catalog = catalog
        self._revoked: set[str] = set()

    def revoke(self, attempt_scope: str) -> None:
        """Stop admitting an attempt that was cancelled or fenced. Open requests still settle."""
        self._revoked.add(attempt_scope)

    def admit(
        self,
        binding: AttemptBinding,
        request_id: str,
        *,
        model: str,
        prompt_tokens: int,
        max_tokens: int | None,
    ) -> RequestRecord:
        """Reserve the upper cost of one request, or refuse it without holding anything.

        `prompt_tokens` is the provider's exact count for this request body.
        """
        if binding.attempt_scope in self._revoked:
            raise RefusedError("revoked", f"{binding.attempt_scope} no longer admits requests")
        if model != binding.model:
            raise RefusedError("model", f"attempt is pinned to {binding.model}, not {model}")
        if max_tokens is None or max_tokens > binding.max_output_tokens:
            raise RefusedError(
                "output_ceiling",
                f"max_tokens {max_tokens} is absent or above {binding.max_output_tokens}",
            )
        if self._ledger.in_flight(binding.attempt_scope):
            raise RefusedError("concurrent", "the attempt already has a request in flight")
        bound = reservation_nanos(prompt_tokens, max_tokens, self._catalog.price(model))
        return self._ledger.reserve(request_id, binding.scopes, bound)

    def settle(
        self,
        binding: AttemptBinding,
        request_id: str,
        *,
        response_model: str,
        usage: Mapping[str, Any],
        provider_request_id: str,
    ) -> Settlement:
        """Settle at the pinned model's price and record which model actually answered."""
        cost = settled_nanos(normalize(usage), self._catalog.price(binding.model))
        record = self._ledger.settle(request_id, cost, provider_request_id)
        return Settlement(
            record=record,
            requested_model=binding.model,
            response_model=response_model,
            model_matches=response_model == binding.model,
        )
