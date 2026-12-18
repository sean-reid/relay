"""A check whose copy has no room is the machine's fault: it is retried without counting as an
environment error, and a tree that can never fit still ends the task."""

import shutil
from collections import namedtuple
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from check_support import sh
from held_out_support import SCRIPT, submit_held_out
from question_support import Ticking

from bundle_fixture import seam
from relay_controller.check_result import is_sandbox_failure
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.enduring import ENVIRONMENT_ERROR_LIMIT, environment_error
from relay_controller.local import _recoverable, carry
from relay_controller.scripted import Script, ScriptedWorker
from relay_controller.verify import Verdict
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

Usage = namedtuple("Usage", "total used free")
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def small_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: Usage(100 << 20, 40 << 20, 60 << 20))


def carried(store: LocalStore, repo: Repo, enduring: bool, rounds: int) -> tuple[str, Any]:
    run_id = submit_held_out(repo, store)
    script = Script(tasks={"api": SCRIPT.tasks["api"][:1] * 12})
    runner = ContainerRunner(cast(DockerSandbox, object()))
    clock = Ticking()
    run = None
    for _ in range(rounds):
        clock.wait(HOUR)
        run = carry(
            *seam(store),
            run_id,
            lambda workspace: ScriptedWorker(script, workspace.commit_all),
            clock,
            runner,
            scripted=True,
            enduring=enduring,
        )
    return run_id, run


def test_a_shortage_is_retried_and_never_counts_as_an_environment_error(
    store: LocalStore, repo: Repo
) -> None:
    run_id, _ = carried(store, repo, True, 2 * ENVIRONMENT_ERROR_LIMIT)
    (found,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert found.state is TaskState.READY
    attempts = store.attempts(run_id, "api")
    assert not any(environment_error(a) for a in attempts)
    checks = [c for a in attempts for c in a.checks]
    assert checks
    assert all(is_sandbox_failure(c.detail) for c in checks)


def test_a_tree_that_can_never_fit_stops_the_task_once_and_names_the_shortage(
    store: LocalStore, repo: Repo
) -> None:
    run_id, run = carried(store, repo, False, 4)
    (found,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    attempts = store.attempts(run_id, "api")
    assert (found.state, found.attempts) == (TaskState.BLOCKED, 1)
    assert attempts[-1].failure_category is FailureCategory.INFRASTRUCTURE
    assert "bytes free and the copy of the tree needs" in found.blocker
    assert run.state is RunState.NEEDS_INPUT


def test_a_verdict_holding_a_shortage_is_recoverable(tmp_path: Path) -> None:
    tree = tmp_path / "work" / "relay-candidate-tree"
    tree.mkdir(parents=True)
    record = run_check(sh("true"), tree, "a" * 40, tmp_path / "run", "e")
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert _recoverable(Verdict(checks=(record,)))
