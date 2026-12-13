"""A run takes over the tasks an earlier run accepted, through the real stores and controller, and
runs the rest on top of them."""

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from carry_support import (
    OWNER,
    WITHOUT_GUIDE,
    Clock,
    Edit,
    again,
    first,
    record_of,
    show,
    states,
    work,
)
from carry_support import backend as backend
from control_support import playing
from slice_support import GOOD, metered, prepare_slice, submit_slice_to

from relay_cli.carry import CarryFrom
from relay_cli.gates import gross_ceiling
from relay_cli.prepare import prepare
from relay_cli.submit import SubmitError, submit
from relay_domain.carry import CARRY_FILE
from relay_domain.loading import load_json
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend
from relay_store.bundles import S3Bundles, bundle_name
from repo_fixture import Repo


def test_a_new_run_takes_over_two_accepted_tasks_and_runs_the_failed_one(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    assert backend.records.run(earlier).state is RunState.INCOMPLETE
    assert states(backend, earlier) == {
        "api": TaskState.ACCEPTED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.FAILED,
    }
    repo.write("README.md", "# demo\n\nmore\n")
    repo.commit("move the source")

    run_id = again(backend, repo, earlier)

    carried = record_of(backend, run_id)
    assert [item.id for item in carried.carried] == ["api", "cli"]
    assert {item.spent_usd for item in carried.carried} == {Decimal("0.0125")}
    (guide,) = carried.open
    assert guide.id == "guide"
    assert guide.reason == f"it was failed in run {earlier}"
    assert not guide.changed

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))

    assert seen == ["guide-1"]
    assert done.state is RunState.PUBLISHING
    tasks = {task.task_id: task for task in backend.records.tasks(run_id)}
    assert {task.state for task in tasks.values()} == {TaskState.ACCEPTED}
    before = {task.task_id: task for task in backend.records.tasks(earlier)}
    for name in ("api", "cli"):
        assert tasks[name].accepted_commit == before[name].accepted_commit
        assert tasks[name].bundle is not None
        origin = tasks[name].carried
        assert origin is not None
        assert (origin.run_id, origin.attempt_id) == (earlier, f"{name}-1")
        assert origin.checks
        assert origin.fingerprint
    assert tasks["guide"].carried is None
    candidate = backend.records.candidate(run_id)
    assert candidate is not None
    assert sorted(step.task_id for step in candidate.integrated) == ["api", "cli", "guide"]
    assert {item.check_id for item in candidate.checks} == {
        "api-has-reach",
        "cli-present",
        "guide-covers-both",
    }
    assert {item.commit for item in candidate.checks} == {candidate.head}
    assert "reach(start)" in show(backend, run_id, f"{candidate.head}:src/api.txt")
    assert "more" in show(backend, run_id, f"{candidate.head}:README.md")


def test_a_changed_check_reopens_its_task_and_the_task_that_builds_on_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    def slower(checks: dict[str, Any]) -> None:
        checks["checks"][0]["timeout_seconds"] = 31

    run_id = again(backend, repo, earlier, acceptance=slower)

    found = record_of(backend, run_id)
    assert [item.id for item in found.carried] == ["cli"]
    reasons = {item.id: (item.reason, item.changed) for item in found.open}
    assert reasons == {
        "api": ("check api-has-reach changed", True),
        "guide": ("its dependency api reopens", True),
    }
    seen: list[str] = []
    assert work(backend, run_id, clock, playing(seen, GOOD)).state is RunState.PUBLISHING
    assert seen == ["api-1", "guide-1"]


def test_a_task_renamed_through_the_carry_map_is_carried(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    def rename(run: dict[str, Any]) -> None:
        run["tasks"][1]["id"] = "console"
        run["tasks"][2]["depends_on"] = ["api", "console"]
        run["carry"] = {"console": "cli"}

    run_id = again(backend, repo, earlier, manifest=rename)

    found = record_of(backend, run_id)
    assert [(item.id, item.source.task_id) for item in found.carried] == [
        ("api", "api"),
        ("console", "cli"),
        ("guide", "guide"),
    ]
    seen: list[str] = []
    assert work(backend, run_id, clock, playing(seen, GOOD)).state is RunState.PUBLISHING
    assert seen == []
    assert set(states(backend, run_id).values()) == {TaskState.ACCEPTED}


def test_a_renamed_task_without_the_map_is_a_new_task(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    def rename(run: dict[str, Any]) -> None:
        run["tasks"][1]["id"] = "console"
        run["tasks"][2]["depends_on"] = ["api", "console"]

    found = record_of(backend, again(backend, repo, earlier, manifest=rename))
    assert [item.id for item in found.carried] == ["api"]
    assert {item.id: item.reason for item in found.open}["console"] == (
        f"run {earlier} has no task console"
    )


def test_a_commit_that_does_not_apply_onto_a_moved_source_reopens(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    repo.write("src/api.txt", "another line\n")
    repo.commit("edit the same file")

    run_id = again(backend, repo, earlier)

    found = record_of(backend, run_id)
    assert [item.id for item in found.carried] == ["cli"]
    reasons = {item.id: item.reason for item in found.open}
    assert reasons["api"].startswith("it does not apply onto the new source")
    assert reasons["guide"] == "its dependency api reopens"
    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))
    assert done.state is RunState.PUBLISHING
    assert seen == ["api-1", "guide-1"]


def test_a_commit_that_changes_what_a_check_of_the_new_run_protects_reopens(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    def protect(checks: dict[str, Any]) -> None:
        checks["checks"][1]["protected_paths"] = ["src/**"]

    found = record_of(backend, again(backend, repo, earlier, acceptance=protect))

    reasons = {item.id: item.reason for item in found.open}
    assert reasons["api"] == "it changes src/api.txt, which check cli-present protects"
    assert reasons["cli"] == "check cli-present changed"
    assert not found.carried


def test_tasks_accepted_without_a_bundle_are_not_carried(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    bundles = backend.bundles
    if isinstance(bundles, S3Bundles):
        bundles = S3Bundles("no-such-bucket", bundles.client)
    else:
        (backend.scratch.run_directory(run_id) / "bundles").write_text("in the way")
    work(backend, run_id, clock, metered(backend.evidence), bundles)
    assert {task.bundle for task in backend.records.tasks(run_id)} == {None}

    found = record_of(backend, again(backend, repo, run_id))

    assert not found.carried
    assert {item.reason for item in found.open} == {"no bundle of its commit was kept"}
    assert all(item.changed for item in found.open)


def corrupt(directory: Path, change: Edit) -> None:
    path = directory / CARRY_FILE
    data = load_json(path.read_text("utf-8"))
    change(data)
    path.write_text(json.dumps(data))


def test_a_carry_record_that_the_store_does_not_back_is_refused_at_queue(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    runs = len(backend.records.runs().runs)

    def queue(change: Edit) -> None:
        directory, prepared = prepare_slice(repo, carry_from=CarryFrom(earlier, backend))
        assert prepared.manifest is not None
        corrupt(directory, change)
        assert prepare(directory, repo.root).ready
        ceiling = str(gross_ceiling(prepared.manifest, prepared.carried))
        submit(directory, backend.records, backend.inputs, OWNER, clock(), approve_ceiling=ceiling)

    def other_bundle(data: dict[str, Any]) -> None:
        data["carried"][0]["bundle"]["sha256"] = "e" * 64

    def other_fingerprint(data: dict[str, Any]) -> None:
        data["carried"][1]["source"]["fingerprint"] = "e" * 64

    def other_commit(data: dict[str, Any]) -> None:
        data["carried"][0]["source"]["commit"] = "e" * 40

    for change, said in (
        (other_bundle, "task api is not accepted in run"),
        (other_fingerprint, "task cli does not have the fingerprint it says"),
        (other_commit, "task api is not accepted in run"),
    ):
        with pytest.raises(SubmitError, match=said):
            queue(change)
    assert len(backend.records.runs().runs) == runs


def remove_bundle(backend: Backend, run_id: str, task_id: str) -> None:
    if isinstance(backend.bundles, S3Bundles):
        backend.bundles.client.delete_object(
            Bucket=backend.bundles.bucket, Key=f"bundles/{run_id}/{task_id}.bundle"
        )
    else:
        (backend.scratch.run_directory(run_id) / bundle_name(task_id)).unlink()


def test_a_bundle_gone_after_queue_leaves_its_task_and_what_builds_on_it_to_run(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    remove_bundle(backend, earlier, "cli")

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))

    assert done.state is RunState.PUBLISHING
    assert seen == ["cli-1", "guide-1"]
    tasks = {task.task_id: task for task in backend.records.tasks(run_id)}
    assert tasks["api"].carried is not None
    assert tasks["cli"].carried is None
    assert tasks["guide"].carried is None
    said = capsys.readouterr().err
    assert "task cli is not carried" in said
    assert "task guide is not carried" in said
    assert "its dependency cli stays open" in said


def test_a_carried_task_is_accepted_again_by_the_run_that_carries_it_onward(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    second = again(backend, repo, earlier)
    work(backend, second, clock, playing([], GOOD))
    third = again(backend, repo, second)

    found = record_of(backend, third)
    assert [item.id for item in found.carried] == ["api", "cli", "guide"]
    assert {item.source.run_id for item in found.carried} == {earlier}
    seen: list[str] = []
    assert work(backend, third, clock, playing(seen, GOOD)).state is RunState.PUBLISHING
    assert seen == []


def test_a_stored_bundle_that_is_not_the_one_kept_is_not_carried_and_nor_is_what_builds_on_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    if isinstance(backend.bundles, S3Bundles):
        backend.bundles.client.put_object(
            Bucket=backend.bundles.bucket, Key=f"bundles/{earlier}/api.bundle", Body=b"junk"
        )
    else:
        (backend.scratch.run_directory(earlier) / bundle_name("api")).write_bytes(b"junk")

    found = record_of(backend, again(backend, repo, earlier))

    assert [item.id for item in found.carried] == ["cli"]
    reasons = {item.id: item.reason for item in found.open}
    assert reasons == {
        "api": "its stored bundle is not the one that was kept",
        "guide": "its dependency api reopens",
    }
