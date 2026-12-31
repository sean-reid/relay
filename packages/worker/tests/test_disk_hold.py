"""A full disk holds the store with a notice, costs no retry, and ends when space returns."""

import contextlib
import copy
import errno
import re
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from disk_support import Disk, install
from drain_support import WINDOW, Removal, stop_and_hang
from drain_support import removal as removal
from loop_cycles import cycles, mid_machine, mid_submitter, notices
from loop_harness import Machine, states
from scripted import ScriptedSandbox
from slice_support import init_repo, submit_local_slice

from bundle_fixture import file_evidence, seam
from relay_controller import container, sandbox_memory, scratch_watch
from relay_controller.checks import LOCAL
from relay_controller.container import DockerSandbox, SetupError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.crashes import (
    DISK_FULL_ATTEMPT,
    DISK_SHORT_ATTEMPT,
    DiskFullError,
    is_disk_full,
    unattributed,
)
from relay_controller.deps_types import DependencyOutageError
from relay_controller.dockerio import SandboxError
from relay_controller.environments import Sandboxes
from relay_controller.holds import Hold
from relay_controller.notices import Notice
from relay_controller.scratch_watch import DiskShortError
from relay_controller.worker import HOST_STOPPED, AttemptHeldError
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, FailureCategory, RunState
from relay_gateway.fake_provider import FakeUpstream
from relay_gateway.serve import Serving
from relay_store.local import LocalStore
from relay_worker import SdkWorker, loop_main
from relay_worker.disk_hold import (
    DISK_DETAIL,
    DISK_REASON,
    RECHECK,
    SHORT_REASON,
    TELL_AGAIN,
    DiskHold,
)
from relay_worker.run import _MonthWatch, work_run

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
DOCKER_FULL = "docker build failed: failed to solve: no space left on device"
ROOM = 0.5
FULL = 0.01


class Volume(Disk):
    """The smallest free share of the worker's volumes. `fill` is what an attempt that runs out
    of room does to it."""

    def __init__(self, free: float = ROOM) -> None:
        super().__init__(free)
        self.filled = False

    def __call__(self) -> float:
        return self.free

    def fill(self) -> None:
        self.free, self.filled = FULL, True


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
        DiskFullError("the disk is full"),
    ],
)
def test_a_write_that_ran_out_of_room_is_a_full_disk(error: Exception) -> None:
    assert is_disk_full(error)


def test_the_cause_of_an_error_is_read_too() -> None:
    try:
        raise OSError(errno.ENOSPC, "No space left on device")
    except OSError as cause:
        error = DependencyOutageError("pip install failed")
        error.__cause__ = cause
    assert is_disk_full(error)


def test_dockers_words_count_only_while_a_volume_is_nearly_full() -> None:
    error = SandboxError(DOCKER_FULL)
    assert not is_disk_full(error)
    assert not is_disk_full(error, lambda: False)
    assert is_disk_full(error, lambda: True)


@pytest.mark.parametrize(
    "error",
    [
        SetupError(f"setup exited 1: {DOCKER_FULL}"),
        DependencyOutageError(f"pip install: {DOCKER_FULL}"),
        OSError(f"{DOCKER_FULL}"),
    ],
)
def test_a_project_s_output_is_never_a_full_disk(error: Exception) -> None:
    assert not is_disk_full(error, lambda: True)


@pytest.mark.parametrize(
    "error",
    [OSError(errno.EACCES, "Permission denied"), SandboxError("docker run failed"), ValueError()],
)
def test_other_errors_are_not_a_full_disk(error: Exception) -> None:
    assert not is_disk_full(error, lambda: True)


def test_nothing_is_held_until_a_step_fails_for_want_of_space(run: RunRecord) -> None:
    heard = Heard()
    hold = DiskHold(heard, Volume(), lambda line: None)
    assert hold(run, T0) is None
    assert heard.notices == []


def test_an_error_while_every_volume_has_room_is_not_a_hold(run: RunRecord) -> None:
    hold = DiskHold(Heard(), Volume(), lambda line: None)
    assert not hold.attempt_failed(OSError(errno.ENOSPC, "No space left on device"))
    assert not hold.step_failed(run.run_id, OSError(errno.ENOSPC, "No space left on device"))
    assert hold(run, T0) is None


def test_the_hold_tells_once_and_ends_when_a_fifth_of_the_volume_is_free(run: RunRecord) -> None:
    volume, heard, said = Volume(FULL), Heard(), list[str]()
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
    volume.free = FULL
    assert hold(run, now) is not None
    assert len(heard.notices) == 1
    assert hold(run, now + TELL_AGAIN) is not None
    assert len(heard.notices) == 2


def test_the_owner_hears_again_every_six_hours_while_the_hold_lasts(run: RunRecord) -> None:
    heard = Heard()
    hold = DiskHold(heard, Volume(FULL), lambda line: None)
    hold.failed()
    now = T0
    while now < T0 + 2 * TELL_AGAIN + timedelta(minutes=5):
        hold(run, now)
        now += RECHECK
    assert [n.at for n in heard.notices] == [T0, T0 + TELL_AGAIN, T0 + 2 * TELL_AGAIN]


def test_a_worker_that_restarts_on_a_full_disk_holds_before_any_attempt(run: RunRecord) -> None:
    heard = Heard()
    hold = DiskHold(heard, Volume(0.04), lambda line: None)
    assert hold(run, T0) == Hold(DISK_REASON, T0 + RECHECK)
    assert len(heard.notices) == 1


def test_a_disk_that_is_merely_getting_full_is_not_held(run: RunRecord) -> None:
    hold = DiskHold(Heard(), Volume(0.1), lambda line: None)
    assert hold(run, T0) is None


def test_a_step_on_a_full_disk_is_said_with_its_run_and_error_type(run: RunRecord) -> None:
    said = list[str]()
    hold = DiskHold(Heard(), Volume(FULL), said.append)
    assert hold.step_failed(run.run_id, OSError(errno.ENOSPC, "No space left on device"))
    assert said == [f"loop: run {run.run_id} stopped on a full disk (OSError)"]
    assert not hold.step_failed(run.run_id, ValueError())
    assert len(said) == 1


def test_a_notice_that_cannot_be_delivered_is_said_and_the_hold_stands(run: RunRecord) -> None:
    class Broken:
        def notify(self, notice: Notice) -> None:
            raise OSError("no outbox")

    said = list[str]()
    hold = DiskHold(Broken(), Volume(FULL), said.append)
    hold.failed()
    assert hold(run, T0) == Hold(DISK_REASON, T0 + RECHECK)
    assert said[-1] == "loop: the notice was not delivered (OSError)"


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


def volumes(volume: Volume, monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """The loop, the hold and the check runner all read Docker's data root through here."""
    install(monkeypatch, root / "data", volume)


def full_disk(
    machine: Machine,
    error: Exception,
    monkeypatch: pytest.MonkeyPatch,
    volume: Volume,
    tmp_path: Path,
) -> None:
    """The first attempt fills the volume and fails with `error`; later ones work."""
    volumes(volume, monkeypatch, tmp_path)

    def behave(tree: Path, out: Path) -> int | None:
        if not volume.filled:
            volume.fill()
            raise error
        return machine._behave(tree, out)

    machine.sandbox = ScriptedSandbox(behave)


def told(machine: Machine) -> int:
    return len([n for n in notices(machine) if n["reason"] == DISK_REASON])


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
    volume = Volume()
    full_disk(machine, error, monkeypatch, volume, tmp_path)
    seen: dict[str, int] = {}

    def each(number: int) -> None:
        if number == 10:
            seen["calls"], seen["notices"] = len(machine.sandbox.calls), told(machine)
            volume.free = ROOM

    cycles(machine, 30, each)
    assert seen == {"calls": 1, "notices": 1}
    assert told(machine) == 1
    first, *rest = store.attempts(run_id, "api")
    assert (first.state, first.detail) == (AttemptState.CANCELLED, DISK_DETAIL)
    assert all(a.state is not AttemptState.CRASHED for a in [first, *rest])
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.infrastructure_retries == 0
    assert states(machine, run_id) == [RunState.PUBLISHING]


def test_an_attempt_that_prints_the_words_while_the_host_has_room_is_not_held(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    volumes(volume, monkeypatch, tmp_path)

    def behave(tree: Path, out: Path) -> int | None:
        raise SandboxError(DOCKER_FULL)

    machine.sandbox = ScriptedSandbox(behave)
    cycles(machine, 3)
    assert told(machine) == 0
    attempts = store.attempts(run_id, "api")
    assert attempts
    assert all(a.detail != DISK_DETAIL for a in attempts)
    assert all(a.state is not AttemptState.CANCELLED for a in attempts)


def test_a_host_cut_during_a_full_disk_error_is_the_cuts_and_not_the_disks(
    machine: Machine,
    tmp_path: Path,
    store: LocalStore,
    removal: Removal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    volumes(volume, monkeypatch, tmp_path)

    def full() -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    stop_and_hang(machine, removal, full)
    assert machine.run(once=False, drain_seconds=WINDOW) == 0
    (attempt,) = store.attempts(run_id, "api")
    assert (attempt.state, attempt.detail) == (AttemptState.CANCELLED, HOST_STOPPED)
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.infrastructure_retries == 0


class NoRoom:
    def set_up(self, tree: Path) -> None:
        raise SandboxError(DOCKER_FULL)


class ChecksOnAFullDisk(ContainerRunner):
    """The container runner against a daemon that has no room until the volume is freed, then
    checks run on this machine."""

    def __init__(self, volume: Volume) -> None:
        super().__init__(Sandboxes(NoRoom()))
        self.volume = volume

    def bound(self, installed: Any) -> "ChecksOnAFullDisk":
        return self

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if not self.volume.filled:
            self.volume.fill()
        if self.volume.free < 0.2:
            return super().execute(definition, tree, log)
        return LOCAL.execute(definition, tree, log)


def test_checks_that_cannot_run_for_want_of_room_hold_the_store_and_cost_no_retry(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    volumes(volume, monkeypatch, tmp_path)
    seen: dict[str, int] = {}

    def each(number: int) -> None:
        if number == 10:
            seen["worked"], seen["told"] = len(machine.worked()), told(machine)
            volume.free = ROOM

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


def test_checks_that_print_the_words_while_the_host_has_room_count_as_before(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    volumes(volume, monkeypatch, tmp_path)
    runner = ChecksOnAFullDisk(volume)
    volume.filled = True
    volume.free = ROOM
    runner.execute = lambda definition, tree, log: ContainerRunner.execute(  # type: ignore[method-assign]
        runner, definition, tree, log
    )
    cycles(machine, 3, runner=runner)
    assert told(machine) == 0
    attempts = store.attempts(run_id, "api")
    assert attempts
    assert all("disk is full" not in a.detail for a in attempts)


@contextlib.contextmanager
def _installing(volume: Volume, tried: list[int]) -> Iterator[dict[str, Any]]:
    tried.append(1)
    if not volume.filled or volume.free < 0.2:
        volume.fill()
        try:
            raise OSError(errno.ENOSPC, "No space left on device")
        except OSError as cause:
            raise DependencyOutageError("pip install: could not write") from cause
    yield {}


def test_an_install_that_cannot_write_for_want_of_room_holds_the_store_with_one_notice(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    tried: list[int] = []
    volumes(volume, monkeypatch, tmp_path)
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
            volume.free = ROOM

    cycles(machine, 30, each, runner=None)
    assert seen == {"worked": 0, "told": 1, "tried": 1}
    assert told(machine) == 1
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.infrastructure_retries == 0
    assert states(machine, run_id) == [RunState.PUBLISHING]


def test_a_hook_that_raises_leaves_the_run_to_the_loop_s_own_backoff(
    machine: Machine,
    tmp_path: Path,
    store: LocalStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    mid_submitter(tmp_path, store)("one")
    volume = Volume()
    tried: list[int] = []
    volumes(volume, monkeypatch, tmp_path)
    monkeypatch.setattr(loop_main, "prepare_for", lambda *a: lambda *b: _installing(volume, tried))
    monkeypatch.setattr(loop_main, "ContainerRunner", lambda sandboxes: LOCAL)

    def broken(self: DiskHold, run_id: str, error: Exception) -> bool:
        raise RuntimeError("hook")

    monkeypatch.setattr(DiskHold, "step_failed", broken)
    cycles(machine, 3, runner=None)
    said = capsys.readouterr().err
    assert "the step error hook failed (RuntimeError)" in said
    assert "failed 1 times" in said


def test_an_enospc_while_every_volume_has_room_is_counted_as_usual(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    volumes(volume, monkeypatch, tmp_path)

    def behave(tree: Path, out: Path) -> int | None:
        raise OSError(errno.ENOSPC, "No space left on device")

    machine.sandbox = ScriptedSandbox(behave)
    cycles(machine, 6)
    assert told(machine) == 0
    attempts = store.attempts(run_id, "api")
    assert len(attempts) >= 2
    assert all(a.detail != DISK_DETAIL for a in attempts)
    assert all(a.state is AttemptState.CRASHED for a in attempts)
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert (task.disk_holds, task.infrastructure_retries) == (0, len(attempts))


def test_a_task_that_fills_the_disk_every_time_is_held_three_times_then_counted(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    volume = Volume()
    volumes(volume, monkeypatch, tmp_path)

    def behave(tree: Path, out: Path) -> int | None:
        volume.fill()
        raise OSError(errno.ENOSPC, "No space left on device")

    machine.sandbox = ScriptedSandbox(behave)

    def each(number: int) -> None:
        volume.free = ROOM

    cycles(machine, 40, each)
    attempts = store.attempts(run_id, "api")
    held = [a for a in attempts if a.detail == DISK_DETAIL]
    counted = [a for a in attempts if a.state is AttemptState.CRASHED]
    assert len(held) == 3
    assert counted
    assert told(machine) == 1
    (task,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert task.disk_holds == 3
    assert task.infrastructure_retries >= 1


def test_a_session_stopped_by_a_short_disk_is_held_and_not_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install(monkeypatch, tmp_path / "data", Disk(FULL, everywhere=True))
    monkeypatch.setattr(sandbox_memory, "MEMINFO", tmp_path / "no-meminfo")
    monkeypatch.setattr(scratch_watch, "DISK_RESERVE", 2 << 40)
    monkeypatch.setattr(scratch_watch, "_spared_until", 0.0)
    killed = threading.Event()

    def docker(*args: str, check: bool = True, timeout: float | None = 120) -> str:
        if args[0] == "kill":
            killed.set()
        return str(64 << 30) if args[0] == "info" else "[]"

    def start(name: str, timeout: float, log: Path, limit: int, **kept: Any) -> Finished:
        assert killed.wait(30)
        return Finished(137)

    monkeypatch.setattr(container, "docker", docker)
    monkeypatch.setattr(container, "start", start)
    tree, out = tmp_path / "tree", tmp_path / "out"
    tree.mkdir()
    out.mkdir()
    with pytest.raises(OSError, match="no space left on device") as caught:
        DockerSandbox("image").run(
            ["agent"],
            tree,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=60,
            log=tmp_path / "log",
        )
    assert unattributed(caught.value)
    # The space came back with the container's files, and the hold is armed all the same.
    hold = DiskHold(Heard(), Volume(ROOM), lambda line: None)
    assert hold.attempt_failed(caught.value)


@pytest.mark.parametrize(
    ("unknown", "said"), [(True, DISK_SHORT_ATTEMPT), (False, DISK_FULL_ATTEMPT)]
)
def test_relay_run_holds_an_attempt_the_disk_ran_short_under_and_starts_nothing_new(
    unknown: bool, said: str
) -> None:
    class Short:
        isolated = True

        def work(self, assignment: Any) -> Any:
            raise DiskShortError("no space left on device", unknown)

    short: list[str] = []
    with pytest.raises(AttemptHeldError, match=re.escape(said)):
        _MonthWatch(Short(), [], short=short).work(None)  # type: ignore[arg-type]
    assert short == [said]


def test_a_short_disk_is_told_once_even_when_the_room_came_back(run: RunRecord) -> None:
    heard = Heard()
    hold = DiskHold(heard, Volume(ROOM), lambda line: None)
    error = DiskShortError("no space left on device", unattributed=True)
    for minute in range(3):
        assert hold.attempt_failed(error)
        assert hold(run, T0 + timedelta(minutes=minute)) is None
    assert [notice.reason for notice in heard.notices] == [SHORT_REASON]
    assert (heard.notices[0].run_id, heard.notices[0].task_id) == (run.run_id, "")
    assert hold.attempt_failed(error)
    hold(run, T0 + TELL_AGAIN)
    assert len(heard.notices) == 2


class Unpaced(BaseException):
    """The run went on starting attempts on a short disk."""


def test_relay_run_starts_no_second_task_once_the_disk_ran_short(
    store: LocalStore, gateway: Serving, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def two_tasks(manifest: dict[str, Any]) -> None:
        first = manifest["tasks"][0]
        manifest["tasks"] = [first, {**copy.deepcopy(first), "id": "api-again"}]

    def one_check(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]

    repo = init_repo(tmp_path / "two")
    run_id = submit_local_slice(repo, store, two_tasks, one_check, at=datetime.now(UTC))
    worked: list[str] = []

    def short(self: SdkWorker, assignment: Any) -> Any:
        worked.append(assignment.task.id)
        if len(worked) > 3:
            raise Unpaced
        raise DiskShortError("no space left on device", unattributed=True)

    @contextlib.contextmanager
    def serving(**options: Any) -> Iterator[Serving]:
        yield gateway

    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    monkeypatch.setattr(SdkWorker, "work", short)
    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setattr("relay_worker.run.bind_address", lambda: "172.17.0.1")
    monkeypatch.setattr("relay_worker.run.build_image", lambda *a: "image")
    monkeypatch.setattr("relay_worker.run.serving", serving)
    monkeypatch.setattr(
        "relay_worker.run.prior_spend", lambda *a, **k: SimpleNamespace(seed=lambda gateway: None)
    )
    work_run(*seam(store), run_id, evidence=file_evidence(store), month_limit_usd=Decimal("50"))
    assert worked == ["api"]
    assert store.attempts(run_id, "api-again") == ()
