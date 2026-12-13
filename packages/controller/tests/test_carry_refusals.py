"""What a carry does with an earlier run it cannot use, through the real stores and controller."""

import copy
from typing import Any

import pytest
from carry_support import (
    Clock,
    again,
    first,
    queue_tampered,
    record_of,
    work,
)
from carry_support import backend as backend
from control_support import playing
from slice_support import GOOD, prepare_slice, stop_at, submit_slice_to

from relay_cli.carry import CarryFrom
from relay_cli.submit import SubmitError
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.bundles import S3Bundles, bundle_name
from relay_store.errors import DamagedRecordError, StoreUnavailableError
from repo_fixture import Repo


def collide(run: dict[str, Any]) -> None:
    """The old cli becomes console, and a task that is new calls itself cli."""
    new = copy.deepcopy(run["tasks"][1])
    new["acceptance_checks"] = ["cli-present2"]
    run["tasks"][1]["id"] = "console"
    run["tasks"].insert(2, new)
    run["tasks"][3]["depends_on"] = ["api", "console", "cli"]
    run["carry"] = {"console": "cli"}
    run["budget"].update(total_usd="7.00", model_usd="6.00")


def more_checks(checks: dict[str, Any]) -> None:
    extra = copy.deepcopy(checks["checks"][1])
    extra["id"] = "cli-present2"
    checks["checks"].append(extra)


def test_a_new_task_named_for_an_old_id_the_map_gives_away_is_not_paired_with_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    run_id = again(backend, repo, earlier, collide, more_checks)

    found = record_of(backend, run_id)
    assert [(item.id, item.source.task_id) for item in found.carried] == [
        ("api", "api"),
        ("console", "cli"),
    ]
    reasons = {item.id: item.reason for item in found.open}
    assert reasons["cli"] == f"the carry map gives task cli of run {earlier} to another task"
    assert "guide" in reasons


def test_an_attempt_of_the_new_task_is_not_taken_for_the_carried_one_of_the_same_name(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier, collide, more_checks)
    with monkeypatch.context() as patched:
        stop_at(patched, "_integrate")
        with pytest.raises(KeyboardInterrupt):
            work(backend, run_id, clock, playing([], GOOD))

    done = work(backend, run_id, clock, playing([], GOOD))

    assert done.state is RunState.PUBLISHING
    candidate = backend.records.candidate(run_id)
    assert candidate is not None
    steps = [(step.task_id, step.attempt_id) for step in candidate.integrated]
    assert ("console", "cli-1") in steps
    assert ("cli", "cli-1") in steps


def test_a_run_of_another_repository_is_not_carried_from(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    def elsewhere(run: dict[str, Any]) -> None:
        run["source"]["repository"] = "OWNER/OTHER"

    other = submit_slice_to(repo, backend.records, backend.inputs, elsewhere)
    work(backend, other, clock, playing([], GOOD))
    _, prepared = prepare_slice(repo, carry_from=CarryFrom(other, backend), ready=False)
    assert [
        f"--from-run {other}: run {other} is of OWNER/OTHER, not OWNER/REPO"
    ] == prepared.problems

    earlier = first(backend, repo, clock)

    def from_other(data: dict[str, Any]) -> None:
        data["from_run"] = other

    with pytest.raises(SubmitError, match=f"run {other} is of OWNER/OTHER, not OWNER/REPO"):
        queue_tampered(backend, repo, clock, earlier, from_other)


def test_a_store_that_cannot_answer_does_not_fail_the_run_and_a_damaged_record_does(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    real = backend.records.tasks
    thrown: list[int] = []

    def flaky(run: str) -> Any:
        if run == earlier and not thrown:
            thrown.append(1)
            raise StoreUnavailableError("throttled")
        return real(run)

    monkeypatch.setattr(backend.records, "tasks", flaky)
    with pytest.raises(StoreUnavailableError):
        work(backend, run_id, clock, playing([], GOOD))
    assert not backend.records.run(run_id).state.value.startswith(("failed", "cancelled"))

    assert work(backend, run_id, clock, playing([], GOOD)).state is RunState.PUBLISHING

    second = again(backend, repo, earlier, lambda run: run.update(project_id="local-slice-2"))

    def broken(run: str) -> Any:
        if run == earlier:
            raise DamagedRecordError("not json")
        return real(run)

    monkeypatch.setattr(backend.records, "tasks", broken)
    failed = work(backend, second, clock, playing([], GOOD))
    assert failed.state is RunState.FAILED
    events = backend.records.events(second)
    assert "cannot be read: DamagedRecordError" in events[-1].rationale


def test_a_bundle_damaged_after_queue_leaves_its_task_and_what_builds_on_it_to_run(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    if isinstance(backend.bundles, S3Bundles):
        backend.bundles.client.put_object(
            Bucket=backend.bundles.bucket, Key=f"bundles/{earlier}/api.bundle", Body=b"junk"
        )
    else:
        (backend.scratch.run_directory(earlier) / bundle_name("api")).write_bytes(b"junk")

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))

    assert done.state is RunState.PUBLISHING
    assert seen == ["api-1", "guide-1"]
    assert "task api is not carried" in capsys.readouterr().err
