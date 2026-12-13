"""A carried task records the install its checks ran against, and a run without that record
runs the task again."""

import pytest
from carry_support import Clock, again, first, record_of, work
from carry_support import backend as backend
from control_support import playing
from slice_support import GOOD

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
        ("guide", "its dependency api reopens", True),
    }
    seen: list[str] = []
    assert work(backend, run_id, clock, playing(seen, GOOD)).state is RunState.PUBLISHING
    assert sorted(seen) == ["api-1", "cli-1", "guide-1"]
