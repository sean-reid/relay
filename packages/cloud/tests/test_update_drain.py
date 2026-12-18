"""Updating with the worker up: its release is set first, the wait for it to stop is bounded and polite,
and what no order makes safe is refused."""

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from relay_cloud import beat, drain_wait, update, worker_release
from relay_cloud.errors import CloudError
from relay_cloud.plans import Plan
from relay_cloud.standin import StandIn, StoppedForTestError
from relay_cloud.worker_size import Resize

HEAD = "a" * 40
BEFORE = "b" * 40


class Machine:
    """The worker machine's state at each read, and a clock that moves only when it is slept on."""

    def __init__(self, states: list[Any]) -> None:
        self.states = states
        self.reads = 0
        self.now = 0.0
        self.slept: list[float] = []
        self.said: list[str] = []

    def state(self, connection: object, instance: str) -> str:
        self.reads += 1
        item = self.states[min(self.reads - 1, len(self.states) - 1)]
        if isinstance(item, Exception):
            raise item
        return str(item)

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def wait(self, **options: Any) -> str | None:
        return drain_wait.wait_for_stop(
            object(),  # type: ignore[arg-type]
            "i-1",
            self.said.append,
            sleep=self.sleep,
            monotonic=lambda: self.now,
            **options,
        )


@pytest.fixture
def machine(monkeypatch: pytest.MonkeyPatch) -> Machine:
    def make(states: list[Any]) -> Machine:
        found = Machine(states)
        monkeypatch.setattr(worker_release, "machine_state", found.state)
        return found

    return make  # type: ignore[return-value]


def test_the_wait_asks_at_a_fixed_interval_and_ends_when_the_machine_stops(
    machine: Any,
) -> None:
    found: Machine = machine(["running", "running", "stopping", "stopped"])
    assert found.wait() == drain_wait.STOPPED
    assert found.slept == [30.0, 30.0, 30.0]
    assert found.reads == 4


@pytest.mark.parametrize("state", ["stopped", "terminated", "shutting-down"])
def test_a_machine_that_is_stopped_or_gone_ends_the_wait_at_once(machine: Any, state: str) -> None:
    found: Machine = machine([state])
    assert found.wait() == drain_wait.STOPPED
    assert found.slept == []


def test_the_wait_says_where_it_stands_every_ten_minutes(machine: Any) -> None:
    found: Machine = machine(["running"] * 60 + ["stopped"])
    assert found.wait() == drain_wait.STOPPED
    assert found.said == [
        "Still waiting: the worker machine is running after 10 minutes.",
        "Still waiting: the worker machine is running after 20 minutes.",
    ]


def test_the_wait_ends_at_its_bound_with_the_machine_still_up(machine: Any) -> None:
    found: Machine = machine(["running"])
    assert found.wait(seconds=100, poll=30) is None
    assert found.slept == [30, 30, 30, 10]
    assert found.now == 100
    assert drain_wait.WAIT_SECONDS == 3 * 3600


def test_a_read_that_fails_is_said_and_asked_again(machine: Any) -> None:
    found: Machine = machine([CloudError("I couldn't read the machine."), "stopped"])
    assert found.wait() == drain_wait.STOPPED
    assert found.said == ["I couldn't read the machine. I will keep trying while I wait."]


def test_ctrl_c_in_the_wait_reaches_the_caller(machine: Any) -> None:
    found: Machine = machine(["running"])

    def interrupt(seconds: float) -> None:
        raise KeyboardInterrupt

    found.sleep = interrupt  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        found.wait()


def seen(**changes: Any) -> beat.Seen:
    base: dict[str, Any] = {
        "state": "running",
        "launched": datetime(2026, 12, 1, tzinfo=UTC),
        "beat": datetime(2026, 12, 2, tzinfo=UTC),
        "release": HEAD,
        "release_host": "i-1",
        "release_at": datetime(2026, 12, 2, tzinfo=UTC),
    }
    return beat.Seen(**(base | changes))


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, True),
        ({"release": BEFORE}, False),
        ({"release": None}, False),
        ({"release_host": "i-2"}, False),
        ({"release_at": None}, False),
        ({"release_at": datetime(2026, 11, 30, tzinfo=UTC)}, False),
        ({"beat": None}, False),
        ({"beat": datetime(2026, 11, 30, tzinfo=UTC)}, False),
        ({"stopped": True}, False),
        ({"state": "stopped"}, False),
    ],
)
def test_a_loop_is_on_a_release_only_when_a_fresh_beat_on_a_running_machine_says_so(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any], expected: bool
) -> None:
    monkeypatch.setattr(beat, "look", lambda *_: seen(**changes))
    assert drain_wait.on_release(object(), "t", "i-1", HEAD) is expected  # type: ignore[arg-type]


def test_a_beat_that_cannot_be_read_is_not_a_loop_on_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_: object) -> beat.Seen:
        raise beat.ReadError("no")

    monkeypatch.setattr(beat, "look", broken)
    assert not drain_wait.on_release(object(), "t", "i-1", HEAD)  # type: ignore[arg-type]


def test_the_wait_also_ends_when_the_machine_stays_up_and_its_loop_beats_on_the_release(
    machine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    found: Machine = machine(["running"])
    beats = iter([False, False, True])
    monkeypatch.setattr(drain_wait, "on_release", lambda *_: next(beats))
    assert found.wait(table="t", release=HEAD) == drain_wait.RESTARTED
    assert found.slept == [30.0, 30.0]


def test_a_running_machine_with_no_table_or_release_to_look_for_only_ends_by_stopping(
    machine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    found: Machine = machine(["running"])
    monkeypatch.setattr(drain_wait, "on_release", lambda *_: True)
    assert found.wait(seconds=60) is None


def test_a_machine_that_is_up_on_the_release_does_not_stop_the_move_but_one_on_the_old_one_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(update, "_awake", lambda *_: "The worker machine i-1 is running.")
    update._require_asleep(object(), object(), lambda: True)  # type: ignore[arg-type]
    with pytest.raises(CloudError, match="is running"):
        update._require_asleep(object(), object(), lambda: False)  # type: ignore[arg-type]
    with pytest.raises(CloudError, match="is running"):
        update._require_asleep(object(), object())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("types", "resize", "expected"),
    [
        ({"aws_lambda_function.api": "update"}, None, True),
        ({"aws_instance.worker": "update"}, None, False),
        ({"aws_ebs_volume.data": "update"}, None, False),
        ({}, Resize("t3.small", "t3.large", 20, 20), False),
    ],
)
def test_a_worker_on_the_release_is_enough_only_when_the_update_leaves_the_machine_alone(
    monkeypatch: pytest.MonkeyPatch,
    types: dict[str, str],
    resize: Resize | None,
    expected: bool,
) -> None:
    monkeypatch.setattr(drain_wait, "on_release", lambda *_: True)
    plan = Plan({a: (k,) for a, k in types.items()}, {a: a.split(".")[0] for a in types})
    ready = update._on_head(object(), Inventory(), "t", HEAD, plan, resize)  # type: ignore[arg-type]
    assert ready() is expected


class Ssm:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    def put_parameter(self, **kwargs: Any) -> None:
        self.log.append(f"put {kwargs['Value']}")


class Inventory:
    def attribute(self, kind: str, name: str, key: str) -> str:
        return "i-1"


def drained(
    log: list[str], next_start: str | None, stand_in: StandIn | None = None
) -> tuple[SimpleNamespace, Any]:
    run = SimpleNamespace(stand_in=stand_in, connection=object())
    return run, lambda: update._drain(run, Inventory(), Ssm(log), HEAD, next_start, "table")  # type: ignore[arg-type]


def test_the_release_is_set_before_the_wait_and_the_wait_ends_the_step(
    machine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    found: Machine = machine(["running", "stopped"])
    monkeypatch.setattr(drain_wait, "on_release", lambda *_: False)
    log: list[str] = []
    monkeypatch.setattr("relay_cloud.drain_wait.time.sleep", found.sleep)
    monkeypatch.setattr("relay_cloud.drain_wait.time.monotonic", lambda: found.now)

    def read(*_: object) -> str:
        log.append("read")
        return found.state(0, "")

    monkeypatch.setattr(worker_release, "machine_state", read)
    _, call = drained(log, BEFORE)
    call()
    assert log == [f"put {HEAD}", "read", "read"]


def test_a_release_already_set_is_not_written_again(
    machine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine(["stopped"])
    log: list[str] = []
    _, call = drained(log, HEAD)
    call()
    assert log == []


def test_ending_after_the_write_leaves_the_release_set_for_the_next_run(
    machine: Any,
) -> None:
    found: Machine = machine(["running"])
    log: list[str] = []
    _, call = drained(log, BEFORE, StandIn("http://127.0.0.1:1", stop_after="drain"))
    with pytest.raises(StoppedForTestError):
        call()
    assert log == [f"put {HEAD}"]
    assert found.reads == 0


def test_a_wait_that_runs_out_says_it_is_draining_and_how_to_carry_on(
    machine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    found: Machine = machine(["running"])
    monkeypatch.setattr(drain_wait, "on_release", lambda *_: False)
    monkeypatch.setattr("relay_cloud.drain_wait.time.sleep", found.sleep)
    monkeypatch.setattr("relay_cloud.drain_wait.time.monotonic", lambda: found.now)
    log: list[str] = []
    _, call = drained(log, BEFORE, StandIn("http://127.0.0.1:1", drain_wait_seconds=120))
    with pytest.raises(CloudError) as error:
        call()
    text = str(error.value)
    assert "still up 2 minutes after I set its release" in text
    assert HEAD[:12] in text
    assert "uv run relay-cloud update" in text
    assert log == [f"put {HEAD}"]


@pytest.mark.parametrize(("back", "unsure"), [((("api", BEFORE),), ()), ((), (("api", BEFORE),))])
def test_an_older_release_is_refused_while_the_worker_is_up(
    back: tuple[tuple[str, str], ...], unsure: tuple[tuple[str, str], ...]
) -> None:
    lead = "Going back to an older commit" if back else "Going to a commit that may be older"
    with pytest.raises(CloudError, match=f"^{lead}"):
        update._require_drainable(back, unsure, "The worker machine i-1 is running.", 0)


def test_a_worker_already_on_the_release_does_not_end_the_wait_when_the_machine_must_stop(
    machine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    found: Machine = machine(["running"])
    monkeypatch.setattr(drain_wait, "on_release", lambda *_: True)
    monkeypatch.setattr("relay_cloud.drain_wait.time.sleep", found.sleep)
    monkeypatch.setattr("relay_cloud.drain_wait.time.monotonic", lambda: found.now)
    log: list[str] = []
    run = SimpleNamespace(
        stand_in=StandIn("http://127.0.0.1:1", drain_wait_seconds=60), connection=object()
    )
    with pytest.raises(CloudError, match="still up"):
        update._drain(run, Inventory(), Ssm(log), HEAD, BEFORE, None)  # type: ignore[arg-type]
    plan = Plan({"aws_instance.worker": ("update",)}, {"aws_instance.worker": "aws_instance"})
    assert update._touches_machine(plan, None)
    assert update._touches_machine(Plan({}, {}), Resize("a", "b", 1, 1))
    assert not update._touches_machine(Plan({}, {}), None)


def test_the_timeout_and_the_notice_say_what_an_older_worker_does() -> None:
    assert "from before this change" in update.DRAINING
    assert "relay-cloud status" in update.DRAINING
    assert "ask you again" in update.DRAINING


def test_a_worker_that_keeps_starting_again_is_given_up_on_after_two_waits() -> None:
    update._require_drainable((), (), "The worker machine i-1 is running.", update.WAITS - 1)
    with pytest.raises(CloudError, match="started again after each of the 2 times"):
        update._require_drainable((), (), "The worker machine i-1 is running.", update.WAITS)
