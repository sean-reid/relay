"""One gateway for many runs and months: each scope is seeded once, before it is first drawn on."""

import uuid
from collections.abc import Callable, Iterator
from datetime import timedelta
from typing import Any

import pytest
from spend_support import fresh_month, leave

from relay_gateway.admission import AttemptBinding, month_scope, run_scope, task_scope
from relay_gateway.serve import Limits, Serving
from relay_store.evidence import EvidenceStore, FileEvidence, Found
from relay_store.local import LocalStore
from relay_worker.spend import DamagedEvidenceError, Seeding, tally

USD = 10**9
TTL = timedelta(minutes=5)


@pytest.fixture
def ids() -> Callable[[str], str]:
    tag = uuid.uuid4().hex[:8]
    return lambda name: f"{tag}-{name}"


@pytest.fixture
def month() -> str:
    return fresh_month()


def start(store: LocalStore, gateway: Serving, month: str, warnings: list[str]) -> Seeding:
    evidence = FileEvidence(store.scratch)
    totals = tally(evidence.read_every(), month, warnings.append)
    return Seeding(gateway, evidence, totals, month, warnings.append, False)


def settled(gateway: Serving, scope: str) -> int | None:
    """What the scope has settled, or None when the ledger does not know the scope yet."""
    try:
        return gateway.ledger.allowance(scope).settled
    except KeyError:
        return None


def test_one_pass_seeds_the_start_month_and_every_run_and_task_found(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    a, b = ids("a"), ids("b")
    earlier = fresh_month()
    leave(store, a, "api", 1, settled=100, month=month)
    leave(store, a, "cli", 1, settled=30, month=month, held=5)
    leave(store, b, "api", 1, settled=40, month=month)
    leave(store, b, "api", 2, settled=900, month=earlier)
    start(store, gateway, month, [])
    assert settled(gateway, month_scope(month)) == 175
    assert settled(gateway, month_scope(earlier)) is None
    assert settled(gateway, run_scope(a)) == 135
    assert settled(gateway, run_scope(b)) == 940
    assert settled(gateway, task_scope(a, "cli")) == 35
    assert settled(gateway, task_scope(b, "api")) == 940


def test_evidence_without_a_month_counts_toward_the_start_month_and_no_other(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    run_id, later = ids("a"), fresh_month()
    leave(store, run_id, "api", 1, settled=100, month=None)
    warnings: list[str] = []
    seeding = start(store, gateway, month, warnings)
    seeding.before_attempt(run_id, later)
    assert settled(gateway, month_scope(month)) == 100
    assert settled(gateway, month_scope(later)) == 0
    assert any(f"counts toward {month}" in line for line in warnings)


def test_seeding_twice_changes_nothing(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    run_id = ids("a")
    leave(store, run_id, "api", 1, settled=100, month=month)
    seeding = start(store, gateway, month, [])
    scopes = [month_scope(month), run_scope(run_id), task_scope(run_id, "api")]
    before = [gateway.ledger.allowance(scope) for scope in scopes]
    start(store, gateway, month, [])
    seeding.before_attempt(run_id, month)
    seeding.before_attempt(run_id, month)
    assert [gateway.ledger.allowance(scope) for scope in scopes] == before


def test_the_first_attempt_of_a_new_month_seeds_that_month_before_it_is_drawn_on(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    run_id, next_month, after = ids("a"), fresh_month(), fresh_month()
    leave(store, run_id, "api", 1, settled=700, month=month)
    leave(store, run_id, "api", 2, settled=10, month=next_month)
    seeding = start(store, gateway, month, [])
    assert settled(gateway, month_scope(next_month)) is None
    seeding.before_attempt(run_id, next_month)
    assert settled(gateway, month_scope(next_month)) == 10
    seeding.before_attempt(run_id, after)
    assert settled(gateway, month_scope(after)) == 0
    assert settled(gateway, month_scope(month)) == 700


def test_a_run_submitted_after_the_start_is_seeded_from_its_evidence_at_its_first_attempt(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    known, new = ids("known"), ids("new")
    leave(store, known, "api", 1, settled=100, month=month)
    seeding = start(store, gateway, month, [])
    leave(store, new, "api", 1, settled=60, month=month)
    assert settled(gateway, run_scope(new)) is None
    seeding.before_attempt(new, month)
    assert settled(gateway, run_scope(new)) == 60
    assert settled(gateway, task_scope(new, "api")) == 60
    leave(store, new, "api", 2, settled=999, month=month)
    seeding.before_attempt(new, month)
    assert settled(gateway, run_scope(new)) == 60


def test_a_scope_with_a_live_reservation_is_never_seeded_again(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    run_id = ids("a")
    seeding = start(store, gateway, month, [])
    binding = AttemptBinding(
        run_id=run_id,
        task_id="api",
        attempt_id="api-1",
        month=month,
        model="claude-sonnet-5-5",
        max_output_tokens=1000,
    )
    seeding.before_attempt(run_id, month)
    gateway.issue(binding, Limits(attempt=USD, task=USD, run=USD, month=USD), TTL)
    gateway.ledger.reserve("req-" + run_id, binding.scopes, USD // 4)
    leave(store, run_id, "api", 1, month=month, settled=0, held=USD)
    seeding.before_attempt(run_id, month)
    for scope in binding.scopes[:3]:
        allowance = gateway.ledger.allowance(scope)
        assert (allowance.settled, allowance.reserved) == (0, USD // 4)


class Flaky:
    """Evidence whose per-run read fails the first `failures` times it is walked."""

    def __init__(self, inner: EvidenceStore, failures: int) -> None:
        self._inner, self.failures = inner, failures

    def read_all(self, run_id: str) -> Iterator[Found]:
        if self.failures:
            self.failures -= 1
            raise OSError("the store did not answer")
        return self._inner.read_all(run_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def test_a_run_whose_evidence_could_not_be_read_is_seeded_on_the_retry(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    new = ids("new")
    files = FileEvidence(store.scratch)
    seeding = Seeding(
        gateway,
        Flaky(files, 1),
        tally(files.read_every(), month, lambda line: None),
        month,
        lambda line: None,
        False,
    )
    leave(store, new, "api", 1, settled=60, month=month)
    with pytest.raises(OSError, match="did not answer"):
        seeding.before_attempt(new, month)
    assert settled(gateway, run_scope(new)) is None
    seeding.before_attempt(new, month)
    assert settled(gateway, run_scope(new)) == 60
    assert settled(gateway, task_scope(new, "api")) == 60


def test_damaged_evidence_refuses_every_time_and_a_run_is_not_marked_seeded(
    store: LocalStore, gateway: Serving, month: str, ids: Callable[[str], str]
) -> None:
    new = ids("new")
    seeding = start(store, gateway, month, [])
    path = leave(store, new, "api", 1, settled=60, month=month)
    path.write_text("{")
    for _ in range(2):
        with pytest.raises(DamagedEvidenceError):
            seeding.before_attempt(new, month)
    assert settled(gateway, run_scope(new)) is None
