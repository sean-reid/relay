"""Checks that cannot run because the machine's disk is full set the task aside with nothing
counted, and checks that only print the words while the machine has room count as before."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from host_cut_support import Cut, Shell, plain
from kept_support import SCOPES, Scene, finishing, scene
from slice_support import GOOD, altered

from relay_controller.container import SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.crashes import DISK_FULL_CHECKS, DiskFullError
from relay_controller.enduring import ENVIRONMENT_ERROR_LIMIT, environment_error
from relay_controller.environments import Sandboxes
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, TaskState

SCRIPT = altered(api=(GOOD.tasks["api"][0],))
MANY = altered(api=(GOOD.tasks["api"][0],) * (ENVIRONMENT_ERROR_LIMIT + 2))
FULL = "no space left on device"


class Full(Shell):
    def run_in_place(self, *args: Any, **named: Any) -> Finished:
        raise SandboxError(f"docker run failed: {FULL}")


class Unwritable:
    """A runner whose check cannot start, in words no sandbox failure carries."""

    isolated = False

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        log.touch()
        return CheckOutcome.ENVIRONMENT_ERROR, None, f"could not start tests: {FULL}"


def kept() -> Any:
    class Worker(finishing(SCOPES["task"])):  # type: ignore[misc]
        pass

    return Worker


def carry(
    run: Scene, worker: Any, shell: Shell, enduring: bool = True, script: Any = SCRIPT
) -> Any:
    return run.carry(script, worker, runner=ContainerRunner(Sandboxes(shell)), enduring=enduring)


def host(monkeypatch: pytest.MonkeyPatch, low: bool) -> None:
    monkeypatch.setattr("relay_controller.local.host_low", lambda *paths: low)


@pytest.mark.parametrize("enduring", [True, False])
def test_checks_on_a_full_disk_leave_the_task_ready_with_nothing_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enduring: bool
) -> None:
    host(monkeypatch, True)
    run = scene(tmp_path, retries=0)
    with pytest.raises(DiskFullError):
        carry(run, plain(Cut()), Full(Cut(), False), enduring)
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    (attempt,) = run.attempts()
    assert (attempt.state, attempt.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert attempt.detail.startswith(DISK_FULL_CHECKS)


def test_a_held_disk_attempt_never_counts_toward_the_environment_error_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host(monkeypatch, True)
    run = scene(tmp_path, retries=0)
    for _ in range(ENVIRONMENT_ERROR_LIMIT + 1):
        run.clock.wait(timedelta(hours=1))
        with pytest.raises(DiskFullError):
            run.carry(MANY, plain(Cut()), runner=Unwritable(), enduring=True)
    attempts = run.attempts()
    assert len(attempts) == ENVIRONMENT_ERROR_LIMIT + 1
    assert not any(environment_error(a) for a in attempts)
    assert run.task().state is TaskState.READY


def test_a_kept_candidate_stays_open_to_be_checked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host(monkeypatch, True)
    run = scene(tmp_path, retries=0)
    with pytest.raises(DiskFullError):
        carry(run, kept(), Full(Cut(), False))
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.SUBMITTED
    host(monkeypatch, False)
    carry(run, kept(), Shell(Cut(), cutting=False))
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED


def test_the_same_words_while_the_machine_has_room_cost_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host(monkeypatch, False)
    run = scene(tmp_path, retries=1)
    carry(run, plain(Cut()), Full(Cut(), False))
    assert run.task().infrastructure_retries == 1
    assert not any(a.detail.startswith(DISK_FULL_CHECKS) for a in run.attempts())


def test_a_cut_during_a_full_disk_error_is_the_cuts_and_not_the_disks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host(monkeypatch, True)
    run = scene(tmp_path, retries=0)
    cut = Cut()

    class Both(Shell):
        def run_in_place(self, *args: Any, **named: Any) -> Finished:
            self.cut.on = True
            raise SandboxError(f"docker run failed: {FULL}")

    carry(run, plain(cut), Both(cut, False))
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.SUBMITTED
