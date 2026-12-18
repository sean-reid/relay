"""Checks whose container call fails because the machine's disk is full set the task aside with
nothing counted. Words a project's own output prints never do."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from disk_support import Disk, install
from host_cut_support import Cut, Shell, plain
from kept_support import SCOPES, Scene, finishing, scene
from slice_support import GOOD, altered

from relay_controller.check_result import Executed
from relay_controller.container import SandboxError, SetupError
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
LOW = 0.03
ROOM = 0.5


class Full(Shell):
    """A check sandbox whose container call fails with Docker's words."""

    def run_in_place(self, *args: Any, **named: Any) -> Finished:
        raise SandboxError(f"docker run failed: {FULL}")


class Printing(Shell):
    """A check sandbox whose setup, the project's own, prints the words and fails."""

    def set_up(self, tree: Path) -> None:
        raise SetupError(f"setup exited with status 1: {FULL}")


class Building:
    """A runner whose Lean build ends broken with the words in its output, as the Lean path
    reports it."""

    isolated = False

    def execute(self, definition: Any, tree: Path, log: Path) -> Executed:
        log.touch()
        return Executed(CheckOutcome.ENVIRONMENT_ERROR, 1, f"the Lean build failed: {FULL}")


def kept() -> Any:
    class Worker(finishing(SCOPES["task"])):  # type: ignore[misc]
        pass

    return Worker


def carry(run: Scene, worker: Any, shell: Any, enduring: bool = True, script: Any = SCRIPT) -> Any:
    runner = shell if isinstance(shell, Building) else ContainerRunner(Sandboxes(shell))
    return run.carry(script, worker, runner=runner, enduring=enduring)


@pytest.fixture
def disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Disk:
    return install(monkeypatch, tmp_path / "data", Disk(LOW))


@pytest.fixture
def everywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Disk:
    return install(monkeypatch, tmp_path / "data", Disk(LOW, everywhere=True))


@pytest.mark.parametrize("enduring", [True, False])
def test_a_container_call_that_fails_on_a_full_disk_leaves_the_task_ready_uncounted(
    tmp_path: Path, disk: Disk, enduring: bool
) -> None:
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


def test_held_disk_attempts_never_count_toward_the_environment_error_limit(
    tmp_path: Path, disk: Disk
) -> None:
    run = scene(tmp_path, retries=0)
    for _ in range(ENVIRONMENT_ERROR_LIMIT + 1):
        run.clock.wait(timedelta(hours=1))
        with pytest.raises(DiskFullError):
            carry(run, plain(Cut()), Full(Cut(), False), script=MANY)
    attempts = run.attempts()
    assert len(attempts) == ENVIRONMENT_ERROR_LIMIT + 1
    assert not any(environment_error(a) for a in attempts)
    assert run.task().state is TaskState.READY


def test_a_kept_candidate_stays_open_to_be_checked_again(tmp_path: Path, disk: Disk) -> None:
    run = scene(tmp_path, retries=0)
    with pytest.raises(DiskFullError):
        carry(run, kept(), Full(Cut(), False))
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.SUBMITTED
    disk.free = ROOM
    carry(run, kept(), Shell(Cut(), cutting=False))
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED


def test_the_same_call_failing_while_the_machine_has_room_costs_a_retry(
    tmp_path: Path, disk: Disk
) -> None:
    disk.free = ROOM
    run = scene(tmp_path, retries=1)
    carry(run, plain(Cut()), Full(Cut(), False))
    assert run.task().infrastructure_retries == 1
    assert not any(a.detail.startswith(DISK_FULL_CHECKS) for a in run.attempts())


@pytest.mark.parametrize("runner", [Printing, Building], ids=["setup", "lean-build"])
def test_a_project_s_output_with_the_words_counts_normally_even_on_a_nearly_full_volume(
    tmp_path: Path, everywhere: Disk, runner: Any
) -> None:
    run = scene(tmp_path, retries=1)
    shell = runner() if runner is Building else runner(Cut(), False)
    carry(run, plain(Cut()), shell)
    assert not any(a.detail.startswith(DISK_FULL_CHECKS) for a in run.attempts())
    assert run.task().state is not TaskState.READY or run.task().infrastructure_retries == 1


def test_a_cut_during_a_full_disk_error_is_the_cuts_and_not_the_disks(
    tmp_path: Path, disk: Disk
) -> None:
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
