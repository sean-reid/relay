"""A full disk holds the store with one notice, costs no retry, and ends when space returns."""

import contextlib
import errno
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import cycles, mid_machine, mid_submitter, notices
from loop_harness import Machine, states
from scripted import ScriptedSandbox

from relay_controller.checks import LOCAL
from relay_controller.container_checks import ContainerRunner
from relay_controller.crashes import is_disk_full
from relay_controller.deps_types import DependencyOutageError
from relay_controller.dockerio import SandboxError
from relay_controller.environments import Sandboxes
from relay_controller.holds import Hold
from relay_controller.notices import Notice
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, FailureCategory, RunState
from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_worker import loop_main
from relay_worker.disk_hold import DISK_DETAIL, DISK_REASON, RECHECK, DiskHold

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
DOCKER_FULL = "docker build failed: failed to solve: no space left on device"


class Volume:
    def __init__(self) -> None:
        self.free = 0.01

    def __call__(self) -> float:
        return self.free


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


@pytest.fixture
def run(store: LocalStore, submit_one: Callable[[], str]) -> RunRecord:
    return store.run(submit_one())


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EDQUOT, "Disk quota exceeded"),
        SandboxError(DOCKER_FULL),
    ],
)
def test_a_full_disk_is_told_by_its_errno_or_docker_s_words(error: Exception) -> None:
    assert is_disk_full(error)


@pytest.mark.parametrize(
    "error",
    [OSError(errno.EACCES, "Permission denied"), SandboxError("docker run failed"), ValueError()],
)
def test_other_errors_are_not_a_full_disk(error: Exception) -> None:
    assert not is_disk_full(error)


def test_nothing_is_held_until_a_step_fails_for_want_of_space(run: RunRecord) -> None:
    volume, heard = Volume(), Heard()
    hold = DiskHold(heard, volume, lambda line: None)
    assert hold(run, T0) is None
    assert heard.notices == []


def test_the_hold_tells_once_and_ends_when_a_fifth_of_the_volume_is_free(run: RunRecord) -> None:
    volume, heard, said = Volume(), Heard(), list[str]()
    hold = DiskHold(heard, volume, said.append)
    hold.failed()
    now = T0
    for _ in range(5):
        assert hold(run, now) == Hold(DISK_REASON, now + RECHECK)
        now += RECHECK
    volume.free = 0.19
    assert hold(run, now) is not None
    volume.free = 0.2
    assert hold(run, now) is None
    assert hold(run, now + timedelta(hours=1)) is None
    assert [(n.run_id, n.task_id, n.reason) for n in heard.notices] == [
        (run.run_id, "", DISK_REASON)
    ]
    assert said[-1] == "loop: the worker's disk has room again"
    hold.failed()
    volume.free = 0.01
    assert hold(run, now) is not None
    assert len(heard.notices) == 2


def test_a_notice_that_cannot_be_delivered_is_said_and_the_hold_stands(run: RunRecord) -> None:
    class Broken:
        def notify(self, notice: Notice) -> None:
            raise OSError("no outbox")

    said = list[str]()
    hold = DiskHold(Broken(), Volume(), said.append)
    hold.failed()
    assert hold(run, T0) == Hold(DISK_REASON, T0 + RECHECK)
    assert said[-1] == "loop: the notice was not delivered (OSError)"


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


def full_disk(machine: Machine, error: Exception, monkeypatch: pytest.MonkeyPatch) -> Volume:
    """Attempts fail with `error` until the volume reports room again."""
    volume = Volume()
    monkeypatch.setattr(loop_main, "free_fraction", lambda path: volume)

    def behave(tree: Path, out: Path) -> int | None:
        if volume.free < 0.2:
            raise error
        return machine._behave(tree, out)

    machine.sandbox = ScriptedSandbox(behave)
    return volume


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(SandboxError(DOCKER_FULL), id="docker"),
        pytest.param(OSError(errno.ENOSPC, "No space left on device"), id="oserror"),
    ],
)
def test_a_full_disk_holds_the_store_costs_no_retry_and_ends_when_space_returns(
    machine: Machine,
    tmp_path: Path,
    store: LocalStore,
    error: Exception,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = full_disk(machine, error, monkeypatch)
    seen: dict[str, int] = {}

    def each(number: int) -> None:
        if number == 10:
            seen["calls"] = len(machine.sandbox.calls)
            seen["notices"] = len([n for n in notices(machine) if n["reason"] == DISK_REASON])
            volume.free = 0.5

    cycles(machine, 30, each)
    assert seen == {"calls": 1, "notices": 1}
    assert [n["reason"] for n in notices(machine)].count(DISK_REASON) == 1
    first, *rest = store.attempts(run_id, "api")
    assert (first.state, first.detail) == (AttemptState.CANCELLED, DISK_DETAIL)
    assert all(a.state is not AttemptState.CRASHED for a in [first, *rest])
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.infrastructure_retries == 0
    assert states(machine, run_id) == [RunState.PUBLISHING]


class NoRoom:
    def set_up(self, tree: Path) -> None:
        raise SandboxError(DOCKER_FULL)


class ChecksOnAFullDisk(ContainerRunner):
    """The container runner against a daemon with no room, until the volume has room again, then
    checks run on this machine."""

    def __init__(self, volume: Volume) -> None:
        super().__init__(Sandboxes(NoRoom()))
        self.volume = volume

    def bound(self, installed: Any) -> "ChecksOnAFullDisk":
        return self

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if self.volume.free < 0.2:
            return super().execute(definition, tree, log)
        return LOCAL.execute(definition, tree, log)


def told(machine: Machine) -> int:
    return len([n for n in notices(machine) if n["reason"] == DISK_REASON])


def test_checks_that_cannot_run_for_want_of_room_hold_the_store_and_cost_no_retry(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    monkeypatch.setattr(loop_main, "free_fraction", lambda path: volume)
    seen: dict[str, int] = {}

    def each(number: int) -> None:
        if number == 10:
            seen["worked"], seen["told"] = len(machine.worked()), told(machine)
            volume.free = 0.5

    cycles(machine, 30, each, runner=ChecksOnAFullDisk(volume))
    assert seen == {"worked": 1, "told": 1}
    assert told(machine) == 1
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.infrastructure_retries == 0
    first = store.attempts(run_id, "api")[0]
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert "disk is full" in first.detail
    assert states(machine, run_id) == [RunState.PUBLISHING]


@contextlib.contextmanager
def _installing(volume: Volume, tried: list[int]) -> Iterator[dict[str, Any]]:
    tried.append(1)
    if volume.free < 0.2:
        raise DependencyOutageError(f"pip install: {DOCKER_FULL}")
    yield {}


def test_an_install_that_cannot_write_for_want_of_room_holds_the_store_with_one_notice(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    tried: list[int] = []
    monkeypatch.setattr(loop_main, "free_fraction", lambda path: volume)
    monkeypatch.setattr(loop_main, "prepare_for", lambda *a: lambda *b: _installing(volume, tried))
    monkeypatch.setattr(loop_main, "ContainerRunner", lambda sandboxes: LOCAL)
    seen: dict[str, int] = {}

    def each(number: int) -> None:
        if number == 10:
            seen["worked"], seen["told"], seen["tried"] = (
                len(machine.worked()),
                told(machine),
                len(tried),
            )
            volume.free = 0.5

    cycles(machine, 30, each, runner=None)
    assert seen == {"worked": 0, "told": 1, "tried": 1}
    assert told(machine) == 1
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.infrastructure_retries == 0
    assert states(machine, run_id) == [RunState.PUBLISHING]
