"""Checks whose container call fails because the machine's disk is full set the task aside with
nothing counted. Words a project's own output prints never do."""

import contextlib
import errno
import io
import threading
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
from relay_controller.container_start import Finished, LogFailed, _drain
from relay_controller.crashes import (
    DISK_FULL_CHECKS,
    MAX_DISK_HOLDS,
    DiskFullError,
    is_disk_full,
)
from relay_controller.enduring import ENVIRONMENT_ERROR_LIMIT, environment_error
from relay_controller.environments import Sandboxes
from relay_controller.held_out import OverlayError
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
    for _ in range(MAX_DISK_HOLDS):
        run.clock.wait(timedelta(hours=1))
        with pytest.raises(DiskFullError):
            carry(run, plain(Cut()), Full(Cut(), False), script=MANY)
    attempts = run.attempts()
    assert len(attempts) == MAX_DISK_HOLDS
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


TINY = 100 << 20


def tiny(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free: float) -> Disk:
    """Every volume is 100 MB, too small for the copy of a check's tree."""
    return install(monkeypatch, tmp_path / "data", Disk(free, everywhere=True, total=TINY))


def test_a_copy_that_does_not_fit_a_nearly_full_volume_is_held_and_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tiny(tmp_path, monkeypatch, LOW)
    run = scene(tmp_path, retries=0)
    with pytest.raises(DiskFullError):
        carry(run, plain(Cut()), Shell(Cut(), False))
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)


def test_a_copy_that_does_not_fit_a_volume_with_room_counts_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tiny(tmp_path, monkeypatch, 0.4)
    run = scene(tmp_path, retries=1)
    carry(run, plain(Cut()), Shell(Cut(), False))
    assert run.task().infrastructure_retries == 1
    assert not any(a.detail.startswith(DISK_FULL_CHECKS) for a in run.attempts())


class Overlaid:
    """A runner whose copy step fails with an error that has the disk's errno as its cause."""

    isolated = False

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError as cause:
            raise OverlayError("the overlay could not be made") from cause


class Writing:
    """A runner whose own write fails with ENOSPC, outside any container call."""

    isolated = False

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")


@pytest.mark.parametrize("runner", [Overlaid, Writing], ids=["overlay", "oserror"])
def test_an_enospc_from_the_checks_is_held_while_a_volume_is_low(
    tmp_path: Path, disk: Disk, runner: Any
) -> None:
    run = scene(tmp_path, retries=0)
    with pytest.raises(DiskFullError):
        run.carry(SCRIPT, plain(Cut()), runner=runner(), enduring=True)
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)


@pytest.mark.parametrize("runner", [Overlaid, Writing], ids=["overlay", "oserror"])
def test_an_enospc_from_the_checks_while_every_volume_has_room_is_not_held(
    tmp_path: Path, disk: Disk, runner: Any
) -> None:
    disk.free = ROOM
    run = scene(tmp_path, retries=1)
    with contextlib.suppress(OSError):
        run.carry(SCRIPT, plain(Cut()), runner=runner(), enduring=True)
    assert not any(a.detail.startswith(DISK_FULL_CHECKS) for a in run.attempts())
    assert run.task().disk_holds == 0


def test_the_fourth_hold_in_a_row_counts_and_a_verdict_clears_the_count(
    tmp_path: Path, disk: Disk
) -> None:
    run = scene(tmp_path, retries=5)
    for held in range(1, MAX_DISK_HOLDS + 1):
        run.clock.wait(timedelta(hours=1))
        with pytest.raises(DiskFullError):
            carry(run, plain(Cut()), Full(Cut(), False), script=MANY)
        assert (run.task().disk_holds, run.task().infrastructure_retries) == (held, 0)
    run.clock.wait(timedelta(hours=1))
    carry(run, plain(Cut()), Full(Cut(), False), script=MANY)
    assert run.task().infrastructure_retries == 1
    assert run.task().disk_holds == MAX_DISK_HOLDS
    disk.free = ROOM
    run.clock.wait(timedelta(hours=1))
    carry(run, plain(Cut()), Shell(Cut(), cutting=False), script=MANY)
    assert run.task().disk_holds == 0


class Pipe:
    def __init__(self) -> None:
        self.chunks = [b"a" * 10, b""]

    def read1(self, size: int) -> bytes:
        return self.chunks.pop(0)


class Full0(io.RawIOBase):
    def write(self, data: Any) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")


def test_a_log_that_cannot_be_written_keeps_the_error_that_stopped_it() -> None:
    failed = LogFailed()
    _drain(Pipe(), Full0(), 100, threading.Event(), failed)  # type: ignore[arg-type]
    assert failed.is_set()
    assert failed.cause is not None
    assert failed.cause.errno == errno.ENOSPC
    error = SandboxError("could not write the log")
    error.__cause__ = failed.cause
    assert is_disk_full(error)


@pytest.mark.parametrize("cutting", [True, False], ids=["cut", "unrunnable"])
def test_a_verdict_that_is_neither_a_pass_nor_a_failure_keeps_the_disk_hold_count(
    tmp_path: Path, disk: Disk, cutting: bool
) -> None:
    run = scene(tmp_path, retries=5)
    with pytest.raises(DiskFullError):
        carry(run, plain(Cut()), Full(Cut(), False), script=MANY)
    assert run.task().disk_holds == 1
    disk.free = ROOM
    run.clock.wait(timedelta(hours=1))
    cut = Cut()
    shell = Shell(cut, cutting=True) if cutting else Full(cut, False)
    carry(run, plain(cut), shell, script=MANY)
    assert run.task().disk_holds == 1
