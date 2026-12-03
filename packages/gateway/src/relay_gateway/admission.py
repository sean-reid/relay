"""Admission of one sampling request against its attempt, its model, and its funds."""

import threading
from collections.abc import Mapping
from typing import Any

from pydantic import Field

from relay_domain.base import Contract
from relay_domain.identifiers import Slug
from relay_gateway.cost import reservation_nanos, settled_nanos
from relay_gateway.ledger import Ledger, RequestRecord, ScopeBusyError
from relay_gateway.pricing import PriceCatalog, UnknownModelError
from relay_gateway.usage import UnpricedUsageError, normalize


def month_scope(month: str) -> str:
    return f"month:{month}"


def run_scope(run_id: str) -> str:
    return f"run:{run_id}"


def task_scope(run_id: str, task_id: str) -> str:
    return f"task:{run_id}/{task_id}"


def pool_scope(run_id: str) -> str:
    return f"pool:{run_id}"


def escalated_scope(run_id: str, task_id: str) -> str:
    return f"escalated:{run_id}/{task_id}"


ATTEMPT_PREFIX = "attempt:"


def attempt_scope(run_id: str, task_id: str, attempt_id: str) -> str:
    return f"{ATTEMPT_PREFIX}{run_id}/{task_id}/{attempt_id}"


def attempt_ids(scope: str) -> tuple[str, str, str]:
    """The run, task, and attempt ids an attempt scope was built from."""
    if not scope.startswith(ATTEMPT_PREFIX):
        raise ValueError(f"{scope!r} is not an attempt scope")
    parts = scope.removeprefix(ATTEMPT_PREFIX).rsplit("/", 2)
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"{scope!r} is not an attempt scope")
    return parts[0], parts[1], parts[2]


class AttemptBinding(Contract):
    """What an attempt credential is good for. Comes from the trusted launch record."""

    run_id: str = Field(min_length=1)
    task_id: Slug
    attempt_id: str = Field(min_length=1)
    month: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}$")
    model: str = Field(min_length=1)
    max_output_tokens: int = Field(ge=1)
    rung: int = Field(default=0, ge=0)

    @property
    def attempt_scope(self) -> str:
        return attempt_scope(self.run_id, self.task_id, self.attempt_id)

    @property
    def scopes(self) -> tuple[str, ...]:
        """The month, the run's funds, the task's funds, and the attempt, in that order. An
        escalated attempt draws on the run's escalation pool and the task's escalated budget
        in place of the run and task scopes."""
        if self.rung:
            funds = (pool_scope(self.run_id), escalated_scope(self.run_id, self.task_id))
        else:
            funds = (run_scope(self.run_id), task_scope(self.run_id, self.task_id))
        return (month_scope(self.month), *funds, self.attempt_scope)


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
        self._lock = threading.Lock()

    def revoke(self, attempt_scope: str) -> None:
        """Stop admitting an attempt that was cancelled or fenced. Open requests still settle."""
        with self._lock:
            self._revoked.add(attempt_scope)

    def is_revoked(self, attempt_scope: str) -> bool:
        with self._lock:
            return attempt_scope in self._revoked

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
        if model != binding.model:
            raise RefusedError("model", f"attempt is pinned to {binding.model}, not {model}")
        if max_tokens is None or max_tokens > binding.max_output_tokens:
            raise RefusedError(
                "output_ceiling",
                f"max_tokens {max_tokens} is absent or above {binding.max_output_tokens}",
            )
        bound = reservation_nanos(prompt_tokens, max_tokens, self._catalog.price(model))
        with self._lock:
            if binding.attempt_scope in self._revoked:
                raise RefusedError("revoked", f"{binding.attempt_scope} no longer admits requests")
            try:
                return self._ledger.reserve(
                    request_id, binding.scopes, bound, exclusive_scope=binding.attempt_scope
                )
            except ScopeBusyError as busy:
                raise RefusedError("concurrent", str(busy)) from None

    def settle(
        self,
        binding: AttemptBinding,
        request_id: str,
        *,
        response_model: str,
        usage: Mapping[str, Any],
        provider_request_id: str,
    ) -> Settlement:
        """Settle once, and record which model actually answered.

        If another priced model answered, the dearer of the two prices is charged. Usage with
        no price leaves the request unknown, holding its funds, and raises.
        """
        if self._ledger.record(request_id).scopes != binding.scopes:
            raise RefusedError("binding", f"request {request_id} belongs to another attempt")
        try:
            normalized = normalize(usage)
            cost = settled_nanos(normalized, self._catalog.price(binding.model))
        except UnpricedUsageError as unpriced:
            self._ledger.mark_unknown(request_id, str(unpriced))
            raise
        if response_model != binding.model:
            try:
                other = settled_nanos(normalized, self._catalog.price(response_model))
            except (UnknownModelError, UnpricedUsageError):
                other = 0
            cost = max(cost, other)
        record = self._ledger.settle(request_id, cost, provider_request_id)
        return Settlement(
            record=record,
            requested_model=binding.model,
            response_model=response_model,
            model_matches=response_model == binding.model,
        )
