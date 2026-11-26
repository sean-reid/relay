"""Limits that hold across invocations: earlier spend in the store counts against a new gateway."""

import itertools
import os
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from relay_gateway.admission import month_scope, run_scope, task_scope
from relay_gateway.serve import Serving
from relay_store.local import LocalStore
from relay_worker.models import Evidence
from relay_worker.sdk_worker import evidence_name
from relay_worker.spend import seed_spend

_MONTHS = itertools.count()


def leave(
    store: LocalStore,
    owner: str,
    task: str,
    attempt: int,
    *,
    settled: int,
    month: str | None,
    held: int = 0,
) -> Path:
    """Write an evidence file the way a worker does, under a run directory of the store."""
    directory = store.root / "runs" / owner / "evidence" / evidence_name(owner)
    directory.mkdir(parents=True, exist_ok=True)
    evidence = Evidence(
        run_id=owner,
        task_id=task,
        attempt_id=f"{task}-{attempt}",
        number=attempt,
        model="claude-sonnet-5-5",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate",
        month=month,
        ledger_nanos=settled,
        held_nanos=held,
    )
    path = directory / f"{evidence_name(f'{task}-{attempt}')}.json"
    path.write_text(evidence.model_dump_json())
    return path


def fresh_month() -> str:
    """A month no other test in this module's shared ledger has used."""
    n = next(_MONTHS)
    return f"{2040 + n // 12}-{n % 12 + 1:02d}"


@pytest.fixture
def month() -> str:
    return fresh_month()


@pytest.fixture
def warnings() -> list[str]:
    return []


@pytest.fixture
def ids() -> Callable[[str], str]:
    tag = uuid.uuid4().hex[:8]
    return lambda name: f"{tag}-{name}"


@pytest.fixture
def seed(gateway: Serving, store: LocalStore, warnings: list[str]) -> Callable[..., Serving]:
    def go(run_id: str, tasks: list[str], month: str) -> Serving:
        seed_spend(gateway, store, run_id, tasks, month, warnings.append)
        return gateway

    return go


def spent(gateway: Serving, scope: str) -> int:
    return gateway.ledger.allowance(scope).settled


def test_a_run_sees_its_own_earlier_spend_in_the_task_run_and_month_scopes(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    leave(store, a, "api", 1, settled=100, month=month)
    leave(store, a, "api", 2, settled=50, held=7, month=month)
    leave(store, a, "cli", 1, settled=30, month=month)
    gateway = seed(a, ["api", "cli", "guide"], month)
    assert spent(gateway, task_scope(a, "api")) == 157
    assert spent(gateway, task_scope(a, "cli")) == 30
    assert spent(gateway, task_scope(a, "guide")) == 0
    assert spent(gateway, run_scope(a)) == 187
    assert spent(gateway, month_scope(month)) == 187


def test_another_run_sees_the_month_spend_and_nothing_else(
    store: LocalStore, seed: Callable[..., Serving], ids: Callable[[str], str]
) -> None:
    this, earlier, later = fresh_month(), fresh_month(), fresh_month()
    a, b, c, d = (ids(name) for name in "abcd")
    leave(store, a, "api", 1, settled=100, month=this)
    leave(store, b, "api", 1, settled=40, month=this)
    leave(store, c, "api", 1, settled=900, month=earlier)
    leave(store, d, "api", 1, settled=5, month=None)
    assert spent(seed(b, ["api"], later), month_scope(later)) == 0
    gateway = seed(b, ["api"], this)
    assert spent(gateway, month_scope(this)) == 140
    assert spent(gateway, run_scope(b)) == 40
    assert spent(gateway, task_scope(b, "api")) == 40


def test_damaged_evidence_is_skipped_with_a_warning_and_the_rest_still_counts(
    store: LocalStore,
    seed: Callable[..., Serving],
    warnings: list[str],
    month: str,
    ids: Callable[[str], str],
) -> None:
    a = ids("a")
    good = leave(store, a, "api", 1, settled=100, month=month)
    directory = good.parent
    (directory / "torn.json").write_text('{"run_id": "x", "task_id"')
    (directory / "list.json").write_text("[]")
    (directory / "typed.json").write_text(
        good.read_text().replace('"ledger_nanos":100', '"ledger_nanos":"lots"')
    )
    (directory / "folder.json").mkdir()
    os.mkfifo(directory / "pipe.json")
    gateway = seed(a, ["api"], month)
    assert spent(gateway, run_scope(a)) == 100
    assert spent(gateway, task_scope(a, "api")) == 100
    assert spent(gateway, month_scope(month)) == 100
    assert all("skipping evidence" in warning for warning in warnings)
    assert {Path(warning.rsplit(": ", 1)[1]).name for warning in warnings} == {
        "torn.json",
        "list.json",
        "typed.json",
        "folder.json",
        "pipe.json",
    }


def test_seeding_twice_does_not_count_twice(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    leave(store, a, "api", 1, settled=100, month=month)
    seed(a, ["api"], month)
    gateway = seed(a, ["api"], month)
    assert spent(gateway, run_scope(a)) == 100
