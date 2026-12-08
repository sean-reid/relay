"""The reservation ledger: reserve an upper bound, send once, settle once.

`MemoryLedger` is the reference behavior for tests and local runs. It says nothing about
DynamoDB transaction semantics; the production adapter has to prove those itself.
"""

import threading
from enum import StrEnum
from typing import Protocol

from pydantic import Field

from relay_domain.base import Contract


class RequestState(StrEnum):
    RESERVED = "reserved"
    SENT = "sent"
    SETTLED = "settled"
    UNKNOWN = "unknown"
    RELEASED = "released"


class Allowance(Contract):
    """One budget scope in nanodollars. `reserved` holds open and unresolved requests."""

    scope: str = Field(min_length=1)
    limit: int = Field(ge=0)
    reserved: int = Field(default=0, ge=0)
    settled: int = Field(default=0, ge=0)

    @property
    def available(self) -> int:
        return self.limit - self.reserved - self.settled


class RequestRecord(Contract):
    """One physical upstream attempt. A client retry is a new record with a new id."""

    request_id: str = Field(min_length=1)
    scopes: tuple[str, ...] = Field(min_length=1)
    reserved: int = Field(ge=0)
    state: RequestState
    settled: int | None = None
    provider_request_id: str | None = None
    note: str = ""


class InsufficientFundsError(Exception):
    def __init__(self, scope: str, needed: int, available: int) -> None:
        super().__init__(f"{scope} has {available} nanodollars available, {needed} needed")
        self.scope = scope
        self.needed = needed
        self.available = available


class LedgerError(Exception):
    pass


class ScopeBusyError(Exception):
    """The scope already has a request in flight and admits one at a time."""


class Ledger(Protocol):
    def reserve(
        self,
        request_id: str,
        scopes: tuple[str, ...],
        amount: int,
        *,
        exclusive_scope: str | None = None,
    ) -> RequestRecord: ...
    def record(self, request_id: str) -> RequestRecord: ...
    def mark_sent(self, request_id: str) -> RequestRecord: ...
    def release_unsent(self, request_id: str) -> RequestRecord: ...
    def settle(self, request_id: str, actual: int, provider_request_id: str) -> RequestRecord: ...
    def mark_unknown(self, request_id: str, note: str) -> RequestRecord: ...
    def allowance(self, scope: str) -> Allowance: ...
    def unresolved(self, scope: str) -> tuple[RequestRecord, ...]: ...
    def in_flight(self, scope: str) -> tuple[RequestRecord, ...]: ...


class MemoryLedger:
    def __init__(self, limits: dict[str, int]) -> None:
        self._lock = threading.Lock()
        self._allowances = {
            scope: Allowance(scope=scope, limit=limit) for scope, limit in limits.items()
        }
        self._requests: dict[str, RequestRecord] = {}
        self._open: dict[str, dict[str, None]] = {}
        self._by_provider_id: dict[str, str] = {}

    def set_limit(self, scope: str, limit: int) -> None:
        """Create a scope or apply an owner-approved change to its limit."""
        with self._lock:
            current = self._allowances.get(scope)
            self._allowances[scope] = (
                Allowance(scope=scope, limit=limit)
                if current is None
                else current.model_copy(update={"limit": limit})
            )

    def seed(self, scope: str, spent: int) -> None:
        """Count spend a scope made before this ledger existed.

        Repeating a seed changes nothing, and a seed never lowers what the scope has settled.
        A scope created here has a limit of zero until `set_limit` gives it one.
        """
        if spent < 0:
            raise LedgerError("spend is a non-negative amount")
        with self._lock:
            current = self._allowances.get(scope)
            self._allowances[scope] = (
                Allowance(scope=scope, limit=0, settled=spent)
                if current is None
                else current.model_copy(update={"settled": max(current.settled, spent)})
            )

    def reserve(
        self,
        request_id: str,
        scopes: tuple[str, ...],
        amount: int,
        *,
        exclusive_scope: str | None = None,
    ) -> RequestRecord:
        """Hold `amount` in every scope, or change nothing and name the scope that fell short.

        With `exclusive_scope`, the hold is refused while that scope has a request reserved or
        sent, in the same step that takes the funds.
        """
        if amount < 0 or len(set(scopes)) != len(scopes) or not scopes:
            raise LedgerError("a reservation is a non-negative amount over distinct scopes")
        with self._lock:
            if request_id in self._requests:
                raise LedgerError(f"request {request_id} already has a reservation")
            if exclusive_scope is not None and self._in_flight(exclusive_scope):
                raise ScopeBusyError(f"{exclusive_scope} already has a request in flight")
            for scope in scopes:
                allowance = self._allowances.get(scope)
                if allowance is None:
                    raise LedgerError(f"unknown budget scope {scope}")
                if allowance.available < amount:
                    raise InsufficientFundsError(scope, amount, allowance.available)
            for scope in scopes:
                self._adjust(scope, reserved=amount)
            record = RequestRecord(
                request_id=request_id, scopes=scopes, reserved=amount, state=RequestState.RESERVED
            )
            self._requests[request_id] = record
            for scope in scopes:
                self._open.setdefault(scope, {})[request_id] = None
            return record

    def mark_sent(self, request_id: str) -> RequestRecord:
        """Record that the request left for the provider; from here its funds are not released."""
        with self._lock:
            record = self._get(request_id)
            if record.state is not RequestState.RESERVED:
                raise LedgerError(f"request {request_id} is {record.state.value}, not reserved")
            return self._put(record, state=RequestState.SENT)

    def release_unsent(self, request_id: str) -> RequestRecord:
        """Return the funds of a request that provably never reached the provider."""
        with self._lock:
            record = self._get(request_id)
            if record.state is RequestState.RELEASED:
                return record
            if record.state is not RequestState.RESERVED:
                raise LedgerError(
                    f"request {request_id} is {record.state.value}; only an unsent request releases"
                )
            for scope in record.scopes:
                self._adjust(scope, reserved=-record.reserved)
            return self._put(record, state=RequestState.RELEASED)

    def settle(self, request_id: str, actual: int, provider_request_id: str) -> RequestRecord:
        """Replace the reservation with the actual cost, once.

        A repeat with the same provider request and amount returns the settled record
        unchanged. An actual cost above the reservation is still recorded in full.
        """
        if actual < 0 or not provider_request_id:
            raise LedgerError("a settlement has a non-negative cost and a provider request id")
        with self._lock:
            record = self._get(request_id)
            if record.state is RequestState.SETTLED:
                if (record.settled, record.provider_request_id) != (actual, provider_request_id):
                    raise LedgerError(
                        f"request {request_id} already settled at {record.settled} "
                        f"for {record.provider_request_id}"
                    )
                return record
            if record.state not in (RequestState.SENT, RequestState.UNKNOWN):
                raise LedgerError(
                    f"request {request_id} is {record.state.value}; nothing to settle"
                )
            owner = self._by_provider_id.setdefault(provider_request_id, request_id)
            if owner != request_id:
                raise LedgerError(
                    f"provider request {provider_request_id} already settled request {owner}"
                )
            for scope in record.scopes:
                self._adjust(scope, reserved=-record.reserved, settled=actual)
            return self._put(
                record,
                state=RequestState.SETTLED,
                settled=actual,
                provider_request_id=provider_request_id,
            )

    def mark_unknown(self, request_id: str, note: str) -> RequestRecord:
        """Keep the funds of a request whose outcome is not known.

        That covers a sent request whose final usage never arrived and a reserved one whose
        process died before it could say whether it sent.
        """
        with self._lock:
            record = self._get(request_id)
            if record.state is RequestState.UNKNOWN:
                return record
            if record.state not in (RequestState.RESERVED, RequestState.SENT):
                raise LedgerError(f"request {request_id} is {record.state.value}; it is resolved")
            return self._put(record, state=RequestState.UNKNOWN, note=note)

    def allowance(self, scope: str) -> Allowance:
        with self._lock:
            return self._allowances[scope]

    def unresolved(self, scope: str) -> tuple[RequestRecord, ...]:
        with self._lock:
            return tuple(
                record
                for record in self._requests.values()
                if scope in record.scopes and record.state is RequestState.UNKNOWN
            )

    def in_flight(self, scope: str) -> tuple[RequestRecord, ...]:
        """Requests in a scope that are reserved or sent and not yet resolved either way."""
        with self._lock:
            return self._in_flight(scope)

    def record(self, request_id: str) -> RequestRecord:
        with self._lock:
            return self._get(request_id)

    def _in_flight(self, scope: str) -> tuple[RequestRecord, ...]:
        return tuple(self._requests[request_id] for request_id in self._open.get(scope, ()))

    def _get(self, request_id: str) -> RequestRecord:
        try:
            return self._requests[request_id]
        except KeyError:
            raise LedgerError(f"no reservation for request {request_id}") from None

    def _put(self, record: RequestRecord, **changes: object) -> RequestRecord:
        updated = record.model_copy(update=changes)
        self._requests[record.request_id] = updated
        if updated.state not in (RequestState.RESERVED, RequestState.SENT):
            for scope in updated.scopes:
                self._open.get(scope, {}).pop(updated.request_id, None)
        return updated

    def _adjust(self, scope: str, *, reserved: int = 0, settled: int = 0) -> None:
        current = self._allowances[scope]
        self._allowances[scope] = current.model_copy(
            update={"reserved": current.reserved + reserved, "settled": current.settled + settled}
        )
