"""A release the host's parameter names that the worker is not running stops new carries and ends in an idle exit."""

import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import MIDMONTH, SMALL_ROUTES, mid_machine, mid_submitter, notices
from loop_harness import Machine, states

from relay_controller.notices import Notice
from relay_domain.states import AttemptState, RunState
from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_worker.images_registry import RegistryError
from relay_worker.release_hold import (
    CHECK_EVERY,
    HOLD_FOR,
    RELEASE_REASON,
    ReleaseHold,
    read_release_parameter,
    running_releases,
)

AFTER = 120.0
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


class Parameter:
    """What the release parameter holds, and how often it was asked."""

    def __init__(self, value: str = "v1") -> None:
        self.value = value
        self.reads = 0
        self.broken: Exception | None = None

    def __call__(self) -> str:
        self.reads += 1
        if self.broken is not None:
            raise self.broken
        return self.value


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


def exits_idle(machine: Machine, parameter: Parameter, **options: Any) -> int:
    return machine.run(
        once=False,
        exit_when_idle=AFTER,
        monotonic=lambda: (machine.clock.now - MIDMONTH).total_seconds(),
        routes=SMALL_ROUTES,
        read_release=parameter,
        running={"v1"},
        **options,
    )


def released(machine: Machine) -> int:
    return len([n for n in notices(machine) if n["reason"] == RELEASE_REASON])


def test_the_parameter_is_read_at_most_every_five_minutes(
    store: LocalStore, submit_one: Callable[[], str]
) -> None:
    run = store.run(submit_one())
    parameter = Parameter()
    hold = ReleaseHold(Heard(), parameter, {"v1"}, lambda line: None)
    now = T0
    for _ in range(40):
        assert hold(run, now) is None
        now += timedelta(seconds=30)
    assert parameter.reads == 4
    assert timedelta(minutes=5) == CHECK_EVERY


def test_a_new_value_holds_for_good_and_tells_once(
    store: LocalStore, submit_one: Callable[[], str]
) -> None:
    run = store.run(submit_one())
    parameter, heard, said = Parameter(), Heard(), list[str]()
    hold = ReleaseHold(heard, parameter, {"v1"}, said.append)
    assert hold(run, T0) is None
    parameter.value = "v2"
    assert hold(run, T0 + CHECK_EVERY) is not None
    reads = parameter.reads
    parameter.value = "v1"
    later = T0 + CHECK_EVERY + timedelta(hours=2)
    held = hold(run, later)
    assert held is not None
    assert held.until == later + HOLD_FOR
    assert parameter.reads == reads
    assert [(n.run_id, n.task_id, n.reason) for n in heard.notices] == [
        (run.run_id, "", RELEASE_REASON)
    ]
    assert said == [f"loop: {RELEASE_REASON}"]


def test_a_read_that_fails_keeps_work_going_and_is_said_once(
    store: LocalStore, submit_one: Callable[[], str]
) -> None:
    run = store.run(submit_one())
    parameter, said = Parameter(), list[str]()
    parameter.broken = RegistryError("aws ssm get-parameter failed: throttled")
    hold = ReleaseHold(Heard(), parameter, {"v1"}, said.append)
    now = T0
    for _ in range(4):
        assert hold(run, now) is None
        now += CHECK_EVERY
    assert len(said) == 1
    parameter.broken = None
    parameter.value = "v2"
    assert hold(run, now) is not None


@pytest.mark.parametrize("value", ["", "two words", "../x", "-v2"])
def test_a_value_the_update_unit_would_refuse_is_not_a_release(
    store: LocalStore, submit_one: Callable[[], str], value: str
) -> None:
    run = store.run(submit_one())
    hold = ReleaseHold(Heard(), Parameter(value), {"v1"}, lambda line: None)
    assert hold(run, T0) is None


def test_a_notice_that_cannot_be_delivered_is_said_and_the_hold_stands(
    store: LocalStore, submit_one: Callable[[], str]
) -> None:
    class Broken:
        def notify(self, notice: Any) -> None:
            raise OSError("no outbox")

    run = store.run(submit_one())
    said = list[str]()
    hold = ReleaseHold(Broken(), Parameter("v2"), {"v1"}, said.append)
    assert hold(run, T0) is not None
    assert said[-1] == "loop: the notice was not delivered (OSError)"


def test_the_running_release_goes_by_its_directory_and_by_what_was_requested(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "releases" / "0123abc"
    (tree / ".venv").mkdir(parents=True)
    assert running_releases({}, tree / ".venv") == frozenset()
    (tmp_path / "releases" / ".requested").write_text("v1.4.0\n")
    assert running_releases({}, tree / ".venv") == {"v1.4.0", "0123abc"}


def test_a_requested_file_that_is_not_a_release_leaves_the_watch_off(tmp_path: Path) -> None:
    (tmp_path / "releases" / "0123abc" / ".venv").mkdir(parents=True)
    (tmp_path / "releases" / ".requested").write_text("not a release\n")
    assert running_releases({}, tmp_path / "releases" / "0123abc" / ".venv") == frozenset()


def test_the_real_reader_asks_ssm_for_the_release_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import relay_worker.release_hold as module

    seen: list[tuple[Any, ...]] = []

    def fake(*args: str, seconds: float) -> str:
        seen.append((args, seconds))
        return "v2"

    monkeypatch.setattr(module, "aws", fake)
    assert read_release_parameter() == "v2"
    ((args, seconds),) = seen
    assert args[:4] == ("ssm", "get-parameter", "--name", "/relay/host/release")
    assert seconds <= 30
    assert sys.prefix


def flips_during_the_attempt(machine: Machine, parameter: Parameter) -> None:
    def flip(call: dict[str, Any]) -> None:
        parameter.value = "v2"
        machine.clock.jump(CHECK_EVERY)

    machine.before_post = flip


def test_a_new_release_lets_the_attempt_finish_stops_carrying_and_exits_idle_once(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    submit = mid_submitter(tmp_path, store)
    first, second = submit("one"), submit("two")
    parameter = Parameter()
    flips_during_the_attempt(machine, parameter)
    assert exits_idle(machine, parameter) == 10
    assert len(machine.worked()) == 1
    worked = machine.worked()[0]
    (waiting,) = {first, second} - {worked}
    (attempt,) = store.attempts(worked, "api")
    assert attempt.state is not AttemptState.CANCELLED
    assert states(machine, worked) == [RunState.PUBLISHING]
    assert not store.attempts(waiting, "api")
    assert released(machine) == 1
    assert len([line for line in machine.said if RELEASE_REASON in line]) == 1


def test_the_same_run_goes_on_to_publishing_when_the_release_matches(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    parameter = Parameter()
    assert exits_idle(machine, parameter) == 10
    assert released(machine) == 0
    assert states(machine, run_id) == [RunState.PUBLISHING]
    assert parameter.reads >= 1


def test_a_parameter_that_cannot_be_read_does_not_stop_the_work(
    machine: Machine, tmp_path: Path, store: LocalStore
) -> None:
    run_id = mid_submitter(tmp_path, store)("one")
    parameter = Parameter()
    parameter.broken = RegistryError("aws ssm get-parameter failed: no route")
    assert exits_idle(machine, parameter) == 10
    assert states(machine, run_id) == [RunState.PUBLISHING]
    assert released(machine) == 0
    assert any("release parameter could not be read" in line for line in machine.said)


def test_a_failed_code_update_this_boot_leaves_the_watch_off(
    machine: Machine, tmp_path: Path, store: LocalStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_worker.host_update import RUN_DIRECTORY_VARIABLE

    directory = tmp_path / "run"
    directory.mkdir()
    (directory / "update-os.result").write_text("ok\n")
    (directory / "update-code.result").write_text("failed\n")
    monkeypatch.setenv(RUN_DIRECTORY_VARIABLE, str(directory))
    run_id = mid_submitter(tmp_path, store)("one")
    parameter = Parameter("v2")
    assert exits_idle(machine, parameter) == 10
    assert parameter.reads == 0
    assert states(machine, run_id) == [RunState.PUBLISHING]
