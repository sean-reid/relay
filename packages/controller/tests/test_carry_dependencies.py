"""A carried task records the install its checks ran against, and a run without that record
runs the task again."""

from datetime import timedelta
from typing import Any

import pytest
from carry_support import Clock, Edit, again, first, installing, queue_tampered, record_of, work
from carry_support import backend as backend
from control_support import playing
from slice_support import GOOD, metered, submit_slice_to

from relay_cli.submit import SubmitError
from relay_controller.deps_types import NO_DEPENDENCIES
from relay_controller.session import Session
from relay_domain.states import RunState
from relay_store.backend import Backend
from repo_fixture import Repo


def test_a_run_without_dependencies_records_the_empty_digest_and_its_tasks_carry(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    for task in backend.records.tasks(earlier):
        (attempt,) = backend.records.attempts(earlier, task.task_id)
        assert attempt.checks
        assert {check.dependency_digest for check in attempt.checks} == {NO_DEPENDENCIES}

    run_id = again(backend, repo, earlier)

    found = record_of(backend, run_id)
    assert found.schema_version == "1.2"
    assert [item.id for item in found.carried] == ["api", "cli", "guide"]
    seen: list[str] = []
    assert work(backend, run_id, clock, playing(seen, GOOD)).state is RunState.PUBLISHING
    assert seen == []


def test_a_task_accepted_before_digests_were_recorded_runs_again(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as old:
        old.setattr(Session, "install_digests", lambda self: {})
        earlier = first(backend, repo, clock)

    run_id = again(backend, repo, earlier)

    found = record_of(backend, run_id)
    assert found.carried == ()
    assert found.schema_version == "1.0"
    assert {(item.id, item.reason, item.changed) for item in found.open} == {
        ("api", "its dependencies were not recorded", True),
        ("cli", "its dependencies were not recorded", True),
        ("guide", "its dependency api runs again", True),
    }
    seen: list[str] = []
    assert work(backend, run_id, clock, playing(seen, GOOD)).state is RunState.PUBLISHING
    assert sorted(seen) == ["api-1", "cli-1", "guide-1"]


SHELL = "shell@project"
NODE = "node@26"


def settled(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    digests: dict[str, str],
    manifest: Edit | None = None,
    acceptance: Edit | None = None,
) -> str:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, manifest, acceptance)
    work(backend, run_id, clock, metered(backend.evidence), dependencies=installing(digests))
    return run_id


def split(run: dict[str, Any]) -> None:
    """The cli task and the guide's check run in the node environment, the rest in the shell."""
    run["tasks"][1]["environment"] = NODE


def split_checks(checks: dict[str, Any]) -> None:
    checks["checks"][1]["environment"] = NODE
    checks["checks"][2]["environment"] = NODE


def test_a_task_carries_when_its_environment_has_the_digest_it_was_accepted_under(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = settled(backend, repo, clock, {SHELL: "a" * 64})
    run_id = again(backend, repo, earlier)

    seen: list[str] = []
    done = work(
        backend, run_id, clock, playing(seen, GOOD), dependencies=installing({SHELL: "a" * 64})
    )

    assert done.state is RunState.PUBLISHING
    assert seen == []


def test_a_task_reopens_when_its_environment_has_another_digest(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = settled(backend, repo, clock, {SHELL: "a" * 64})
    run_id = again(backend, repo, earlier)

    seen: list[str] = []
    done = work(
        backend, run_id, clock, playing(seen, GOOD), dependencies=installing({SHELL: "b" * 64})
    )

    assert done.state is RunState.PUBLISHING
    assert sorted(seen) == ["api-1", "cli-1", "guide-1"]
    assert "dependencies changed in environment shell@project" in capsys.readouterr().err


def test_a_lock_that_gains_an_install_reopens_a_task_accepted_with_none(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = settled(backend, repo, clock, {})
    run_id = again(backend, repo, earlier)

    seen: list[str] = []
    work(backend, run_id, clock, playing(seen, GOOD), dependencies=installing({SHELL: "b" * 64}))

    assert sorted(seen) == ["api-1", "cli-1", "guide-1"]


def test_only_the_tasks_of_an_environment_whose_lock_changed_reopen_with_what_builds_on_them(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = settled(backend, repo, clock, {SHELL: "a" * 64, NODE: "c" * 64}, split, split_checks)
    run_id = again(backend, repo, earlier, split, split_checks)
    assert [item.id for item in record_of(backend, run_id).carried] == ["api", "cli", "guide"]

    seen: list[str] = []
    done = work(
        backend,
        run_id,
        clock,
        playing(seen, GOOD),
        dependencies=installing({SHELL: "b" * 64, NODE: "c" * 64}),
    )

    assert done.state is RunState.PUBLISHING
    assert seen == ["api-1", "guide-1"]
    tasks = {task.task_id: task for task in backend.records.tasks(run_id)}
    assert tasks["cli"].carried is not None
    said = capsys.readouterr().err
    assert "task api is not carried" in said
    assert "its dependency api stays open" in said


def test_reopening_by_digest_past_the_approval_line_waits_for_the_owner(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    def dear(run: dict[str, Any]) -> None:
        for task in run["tasks"]:
            task["model_budget_usd"] = "10.00"
        run["budget"].update(total_usd="33.00", model_usd="31.00")

    earlier = settled(backend, repo, clock, {}, dear)
    run_id = again(backend, repo, earlier, manifest=dear)

    seen: list[str] = []
    held = work(
        backend, run_id, clock, playing(seen, GOOD), dependencies=installing({SHELL: "b" * 64})
    )

    assert held.state is RunState.NEEDS_INPUT
    assert seen == []
    (asked,) = backend.records.questions(run_id)
    assert "dependencies changed in environment shell@project" in asked.text
    assert "over the $25 approval line" in asked.text


def test_a_run_whose_installs_are_not_bound_carries_nothing(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = settled(backend, repo, clock, {SHELL: "a" * 64})
    run_id = again(backend, repo, earlier)
    late = backend.records.run(run_id).submitted_at + timedelta(days=1000)

    done = work(
        backend, run_id, lambda: late, playing([], GOOD), dependencies=installing({SHELL: "a" * 64})
    )

    assert done.state in (RunState.FAILED, RunState.INCOMPLETE)
    assert all(task.carried is None for task in backend.records.tasks(run_id))


def test_a_record_whose_check_lost_its_digest_is_not_backed_by_the_store(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = settled(backend, repo, clock, {SHELL: "a" * 64})

    def lose(data: dict[str, Any]) -> None:
        check = data["carried"][0]["source"]["checks"][0]
        del check["dependency_digest"]

    with pytest.raises(SubmitError):
        queue_tampered(backend, repo, clock, earlier, lose)
