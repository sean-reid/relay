"""The Docker hold and the composition of holds."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from relay_controller.holds import Hold
from relay_controller.notices import Notice
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.local import LocalStore
from relay_worker.loop_holds import (
    DOCKER_REASON,
    FIRST_WAIT,
    LONGEST_WAIT,
    RECHECK,
    DockerHold,
    first_hold,
)

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class Daemon:
    """What the hold asks: whether Docker answers, and how often it was asked."""

    def __init__(self) -> None:
        self.up = False
        self.asked = 0

    def __call__(self) -> bool:
        self.asked += 1
        return self.up


class Heard:
    def __init__(self) -> None:
        self.notices: list[Notice] = []

    def notify(self, notice: Notice) -> None:
        self.notices.append(notice)


@pytest.fixture
def run(store: LocalStore, submit_one: Callable[..., str]) -> RunRecord:
    return store.run(submit_one())


@pytest.fixture
def daemon() -> Daemon:
    return Daemon()


@pytest.fixture
def heard() -> Heard:
    return Heard()


@pytest.fixture
def prepared() -> list[str]:
    return []


@pytest.fixture
def hold(daemon: Daemon, heard: Heard, prepared: list[str]) -> DockerHold:
    return DockerHold(heard, daemon, lambda run: prepared.append(run.run_id), lambda line: None)


def test_a_run_is_held_while_docker_does_not_answer_and_nothing_is_prepared(
    hold: DockerHold, run: RunRecord, daemon: Daemon, prepared: list[str]
) -> None:
    assert hold(run, T0) == Hold(DOCKER_REASON, T0 + FIRST_WAIT)
    assert prepared == []


def test_the_daemon_is_asked_again_only_once_the_hold_ends(
    hold: DockerHold, run: RunRecord, daemon: Daemon
) -> None:
    hold(run, T0)
    assert hold(run, T0 + FIRST_WAIT / 2) == Hold(DOCKER_REASON, T0 + FIRST_WAIT)
    assert daemon.asked == 1
    hold(run, T0 + FIRST_WAIT)
    assert daemon.asked == 2


def test_the_wait_doubles_to_five_minutes_and_the_owner_hears_once(
    hold: DockerHold, run: RunRecord, heard: Heard
) -> None:
    now, waits = T0, []
    for _ in range(8):
        held = hold(run, now)
        assert held is not None
        waits.append(held.until - now)
        now = held.until
    assert waits[:3] == [FIRST_WAIT, FIRST_WAIT * 2, FIRST_WAIT * 4]
    assert waits[-1] == LONGEST_WAIT
    assert max(waits) == LONGEST_WAIT
    assert [(n.run_id, n.task_id, n.reason, n.count) for n in heard.notices] == [
        (run.run_id, "", DOCKER_REASON, 1)
    ]


def test_runs_go_on_once_docker_answers_and_a_second_outage_is_a_new_notice(
    hold: DockerHold, run: RunRecord, daemon: Daemon, heard: Heard, prepared: list[str]
) -> None:
    first = hold(run, T0)
    assert first is not None
    daemon.up = True
    assert hold(run, first.until) is None
    assert prepared == [run.run_id]
    daemon.up = False
    later = first.until + RECHECK
    assert hold(run, later) == Hold(DOCKER_REASON, later + FIRST_WAIT)
    assert len(heard.notices) == 2


def test_a_daemon_that_answers_is_asked_at_most_every_ten_seconds(
    hold: DockerHold, run: RunRecord, daemon: Daemon, prepared: list[str]
) -> None:
    daemon.up = True
    for seconds in (0, 1, 5, 9):
        assert hold(run, T0 + timedelta(seconds=seconds)) is None
    assert daemon.asked == 1
    assert hold(run, T0 + RECHECK) is None
    assert daemon.asked == 2
    assert len(prepared) == 5


def test_a_run_in_verifying_is_held_too(hold: DockerHold, run: RunRecord) -> None:
    verifying = run.model_copy(update={"state": RunState.VERIFYING})
    assert hold(verifying, T0) == Hold(DOCKER_REASON, T0 + FIRST_WAIT)


def test_a_preparation_that_fails_is_that_runs_failure_and_not_a_hold(
    run: RunRecord, daemon: Daemon, heard: Heard
) -> None:
    def build(run: RunRecord) -> None:
        raise RuntimeError("the image did not build")

    daemon.up = True
    hold = DockerHold(heard, daemon, build, lambda line: None)
    with pytest.raises(RuntimeError, match="did not build"):
        hold(run, T0)
    assert heard.notices == []


def holding(reason: str, wait: timedelta) -> Callable[[RunRecord, datetime], Hold | None]:
    return lambda run, now: Hold(reason, now + wait)


def test_the_first_hold_in_force_wins_and_an_ended_one_is_skipped(run: RunRecord) -> None:
    def quiet(run: RunRecord, now: datetime) -> Hold | None:
        return None

    ended = holding("ended", timedelta(0))
    month = holding("month", timedelta(hours=1))
    docker = holding("docker", timedelta(minutes=1))
    assert first_hold(quiet, ended, month, docker)(run, T0) == Hold(
        "month", T0 + timedelta(hours=1)
    )
    assert first_hold(docker, month)(run, T0) == Hold("docker", T0 + timedelta(minutes=1))
    assert first_hold(quiet, ended)(run, T0) is None
    assert first_hold()(run, T0) is None
