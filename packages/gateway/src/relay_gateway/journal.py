"""A per-attempt request journal: what an attempt reserved, and what came of it, on disk.

Each line is one JSON object holding request ids and nanodollars and nothing else:

    {"event":"open","scope":"attempt:<run>/<task>/<attempt>","limit":<nanos>}
    {"event":"sent","request":"<id>","reserved":<nanos>}
    {"event":"settled","request":"<id>","nanos":<nanos>}
    {"event":"unknown","request":"<id>"}

The sent line is durable before the request leaves. The settled and unknown lines follow the
in-memory change and are best effort: a missing one makes `fold` hold that request's
reservation. That is never less than the cost unless the cost overshot its reservation, so a
settled line whose cost is above the reservation is synced too.

Recovery can still under-count by the overshoot (the cost above the reservation) when the process
dies while such a request is in flight, or after its settle in memory and before its synced line
reached disk: it then holds only the reservation.
"""

import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from relay_gateway.admission import ATTEMPT_PREFIX, attempt_ids
from relay_gateway.ledger import LedgerError, MemoryLedger, RequestRecord, RequestState

LOG = logging.getLogger("relay_gateway")


class Journal(Protocol):
    def append(
        self, attempt_scope: str, entry: Mapping[str, Any], *, durable: bool = False
    ) -> None:
        """Add one line to the attempt's journal. With `durable`, return only once it is on
        stable storage. Raises when the line cannot be written."""


def header(scope: str, limit: int) -> dict[str, Any]:
    return {"event": "open", "scope": scope, "limit": limit}


@dataclass(frozen=True)
class Folded:
    """What a journal says an attempt spent. `held_nanos` is the reservations of requests that
    were sent and never settled, `unresolved` their count."""

    scope: str
    limit: int
    settled_nanos: int
    held_nanos: int
    requests: int
    unresolved: int


class JournaledLedger(MemoryLedger):
    """A ledger whose sent requests are journaled before they are marked sent."""

    def __init__(self, limits: dict[str, int], journal: Journal) -> None:
        super().__init__(limits)
        self._journal = journal

    def mark_sent(self, request_id: str) -> RequestRecord:
        """Journal the request durably, then mark it sent. If the journal refuses, nothing
        changes and the caller releases the unsent request."""
        record = self.record(request_id)
        if record.state is RequestState.RESERVED:
            entry = {"event": "sent", "request": request_id, "reserved": record.reserved}
            self._journal.append(_attempt(record), entry, durable=True)
        return super().mark_sent(request_id)

    def settle(self, request_id: str, actual: int, provider_request_id: str) -> RequestRecord:
        before = self.record(request_id)
        record = super().settle(request_id, actual, provider_request_id)
        if before.state is not RequestState.SETTLED:
            entry = {"event": "settled", "request": request_id, "nanos": actual}
            self._note(record, entry, durable=actual > before.reserved)
        return record

    def mark_unknown(self, request_id: str, note: str) -> RequestRecord:
        was = self.record(request_id).state
        record = super().mark_unknown(request_id, note)
        if was is RequestState.SENT:
            self._note(record, {"event": "unknown", "request": request_id})
        return record

    def _note(self, record: RequestRecord, entry: Mapping[str, Any], durable: bool = False) -> None:
        try:
            self._journal.append(_attempt(record), entry, durable=durable)
        except Exception as error:
            if durable:
                LOG.error(
                    "request %s settled at %s nanos above its reservation of %s and the journal "
                    "line was not written: %s",
                    record.request_id,
                    entry.get("nanos"),
                    record.reserved,
                    error,
                )
            else:
                LOG.warning("request %s: journal line not written: %s", record.request_id, error)


def _attempt(record: RequestRecord) -> str:
    for scope in record.scopes:
        if scope.startswith(ATTEMPT_PREFIX):
            return scope
    raise LedgerError(f"request {record.request_id} has no attempt scope to journal under")


def fold(lines: Iterable[bytes]) -> Folded | None:
    """What a journal's lines say an attempt spent, or None when the journal is damaged.

    A last line with no newline was cut off by the process dying and is ignored: it is a sent
    line that never finished, so the request had not left, or a settled line, which only makes
    the request held. Any other line that is not one of the events above, in order, damages it.
    """
    complete = list(lines)
    if complete and not complete[-1].endswith(b"\n"):
        complete.pop()
    entries: list[dict[str, Any]] = []
    for line in complete:
        try:
            entry = json.loads(line)
        except (ValueError, RecursionError):
            return None
        if not isinstance(entry, dict):
            return None
        entries.append(entry)
    if not entries:
        return None
    opened, *rest = entries
    scope, limit = opened.get("scope"), _nanos(opened.get("limit"))
    if opened.get("event") != "open" or limit is None or not _is_attempt(scope):
        return None
    reserved: dict[str, int] = {}
    settled: dict[str, int] = {}
    for entry in rest:
        request = entry.get("request")
        if not isinstance(request, str) or not request:
            return None
        match entry.get("event"):
            case "sent":
                amount = _nanos(entry.get("reserved"))
                if amount is None or request in reserved:
                    return None
                reserved[request] = amount
            case "settled":
                cost = _nanos(entry.get("nanos"))
                if cost is None or request not in reserved or settled.get(request, cost) != cost:
                    return None
                settled[request] = cost
            case "unknown":
                if request not in reserved:
                    return None
            case _:
                return None
    open_requests = [request for request in reserved if request not in settled]
    return Folded(
        scope=str(scope),
        limit=limit,
        settled_nanos=sum(settled.values()),
        held_nanos=sum(reserved[request] for request in open_requests),
        requests=len(reserved),
        unresolved=len(open_requests),
    )


def _nanos(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _is_attempt(scope: object) -> bool:
    if not isinstance(scope, str):
        return False
    try:
        attempt_ids(scope)
    except ValueError:
        return False
    return True
