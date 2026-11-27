"""Limits that hold across invocations: earlier spend in the store counts against a new gateway."""

import itertools
import os
import uuid
from collections.abc import Callable
from pathlib import Path

import pytest

from relay_gateway.admission import month_scope, run_scope, task_scope
from relay_gateway.serve import Serving
from relay_store.evidence import FileEvidence, evidence_name
from relay_store.local import LocalStore
from relay_worker.models import Evidence
from relay_worker.sdk_worker import PROVISIONAL_DETAIL
from relay_worker.spend import DamagedEvidenceError, prior_spend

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
    def go(run_id: str, tasks: list[str], month: str, ignore: bool = False) -> Serving:
        prior_spend(
            FileEvidence(store.scratch), run_id, tasks, month, warnings.append, ignore
        ).seed(gateway)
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
    a, b, c = (ids(name) for name in "abc")
    leave(store, a, "api", 1, settled=100, month=this)
    leave(store, b, "api", 1, settled=40, month=this)
    leave(store, c, "api", 1, settled=900, month=earlier)
    assert spent(seed(b, ["api"], later), month_scope(later)) == 0
    gateway = seed(b, ["api"], this)
    assert spent(gateway, month_scope(this)) == 140
    assert spent(gateway, run_scope(b)) == 40
    assert spent(gateway, task_scope(b, "api")) == 40


def test_evidence_without_a_month_counts_toward_the_current_month_with_a_warning(
    store: LocalStore,
    seed: Callable[..., Serving],
    warnings: list[str],
    month: str,
    ids: Callable[[str], str],
) -> None:
    a, b = ids("a"), ids("b")
    leave(store, a, "api", 1, settled=100, month=None)
    leave(store, b, "api", 1, settled=40, month=month)
    gateway = seed(b, ["api"], month)
    assert spent(gateway, month_scope(month)) == 140
    assert spent(gateway, run_scope(b)) == 40
    assert len(warnings) == 1
    assert f"counts toward {month}" in warnings[0]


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
    with pytest.raises(DamagedEvidenceError) as refused:
        seed(a, ["api"], month)
    assert {Path(path).name for path in refused.value.paths} == {
        "torn.json",
        "list.json",
        "typed.json",
        "folder.json",
        "pipe.json",
    }
    assert "--ignore-damaged-evidence" in str(refused.value)
    assert warnings == []
    gateway = seed(a, ["api"], month, ignore=True)
    assert spent(gateway, run_scope(a)) == 100
    assert spent(gateway, task_scope(a, "api")) == 100
    assert spent(gateway, month_scope(month)) == 100
    assert all("is not counted" in warning for warning in warnings)
    assert {Path(warning.rsplit(": ", 1)[1]).name for warning in warnings} == {
        "torn.json",
        "list.json",
        "typed.json",
        "folder.json",
        "pipe.json",
    }


@pytest.mark.parametrize("field", ["ledger_nanos", "held_nanos"])
@pytest.mark.parametrize("value", ["-5", "1.5", "7.0", '"7"', "true", "null"])
def test_a_figure_that_is_not_a_non_negative_integer_makes_the_file_damaged(
    field: str,
    value: str,
    store: LocalStore,
    seed: Callable[..., Serving],
    month: str,
    ids: Callable[[str], str],
) -> None:
    a = ids("a")
    good = leave(store, a, "api", 1, settled=0, month=month)
    good.write_text(good.read_text().replace(f'"{field}":0', f'"{field}":{value}'))
    with pytest.raises(DamagedEvidenceError):
        seed(a, ["api"], month)


def test_in_an_evidence_directory_only_regular_files_and_directories_are_trusted(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    good = leave(store, a, "api", 1, settled=100, month=month)
    (good.parent / "attempt.log").write_text("fine\n")
    seed(a, ["api"], month)
    (good.parent / "huge.json").write_text(" " * ((1 << 20) + 1))
    with pytest.raises(DamagedEvidenceError, match=r"huge\.json"):
        seed(a, ["api"], month)
    (good.parent / "huge.json").unlink()
    os.mkfifo(good.parent / "odd.log")
    with pytest.raises(DamagedEvidenceError, match=r"odd\.log"):
        seed(a, ["api"], month)
    (good.parent / "odd.log").unlink()
    (good.parent / "link.log").symlink_to(good)
    with pytest.raises(DamagedEvidenceError, match=r"link\.log"):
        seed(a, ["api"], month)


def test_seeding_twice_does_not_count_twice(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    leave(store, a, "api", 1, settled=100, month=month)
    seed(a, ["api"], month)
    gateway = seed(a, ["api"], month)
    assert spent(gateway, run_scope(a)) == 100


def test_a_directory_that_cannot_be_listed_is_damage_not_zero_spend(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    good = leave(store, a, "api", 1, settled=100, month=month)
    hidden = good.parent / "ab12"
    hidden.mkdir()
    (hidden / "inner.json").write_text("{}")
    hidden.chmod(0)
    try:
        with pytest.raises(DamagedEvidenceError) as refused:
            seed(a, ["api"], month)
        assert refused.value.paths == [str(hidden)]
        assert spent(seed(a, ["api"], month, ignore=True), run_scope(a)) == 100
    finally:
        hidden.chmod(0o700)


def test_an_evidence_directory_or_runs_directory_that_cannot_be_listed_is_damage(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    good = leave(store, a, "api", 1, settled=100, month=month)
    evidence = good.parent.parent
    evidence.chmod(0)
    try:
        with pytest.raises(DamagedEvidenceError) as refused:
            seed(a, ["api"], month)
        assert refused.value.paths == [str(evidence)]
    finally:
        evidence.chmod(0o700)
    runs = store.root / "runs"
    runs.chmod(0)
    try:
        with pytest.raises(DamagedEvidenceError) as refused:
            seed(a, ["api"], month)
        assert refused.value.paths == [str(runs)]
    finally:
        runs.chmod(0o700)


def test_a_missing_runs_or_evidence_directory_is_simply_empty(
    store: LocalStore, seed: Callable[..., Serving], month: str, ids: Callable[[str], str]
) -> None:
    a = ids("a")
    assert spent(seed(a, ["api"], month), run_scope(a)) == 0
    (store.root / "runs" / a).mkdir(parents=True)
    assert spent(seed(a, ["api"], month), run_scope(a)) == 0


def test_a_provisional_file_is_warned_about_with_its_whole_limit(
    store: LocalStore,
    seed: Callable[..., Serving],
    warnings: list[str],
    month: str,
    ids: Callable[[str], str],
) -> None:
    a = ids("a")
    path = leave(store, a, "api", 1, settled=0, held=1_500_000_000, month=month)
    path.write_text(path.read_text().replace('"detail":""', f'"detail":"{PROVISIONAL_DETAIL}"'))
    gateway = seed(a, ["api"], month)
    assert spent(gateway, task_scope(a, "api")) == 1_500_000_000
    (warning,) = warnings
    assert warning == (
        f"{path}: attempt api-1 of task api did not finish, so its whole limit of $1.50 is counted"
    )
