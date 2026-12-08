import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from relay_controller.enduring import backoff
from relay_controller.heartbeat import Beacon
from relay_controller.loop_state import (
    HEARTBEAT,
    STATE,
    LoopState,
    StateError,
    may_beat_early,
    ran_before,
)
from relay_store.local import LocalStore

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
RUN = "a" * 32


def hold(seconds: int) -> Callable[[int], timedelta]:
    return lambda count: timedelta(seconds=seconds)


def test_the_first_start_sets_the_cutover_and_later_starts_keep_it(tmp_path: Path) -> None:
    first = LoopState.open(tmp_path, T0)
    assert first.cutover_at == T0
    again = LoopState.open(tmp_path, T0 + timedelta(days=3))
    assert again.cutover_at == T0
    on_disk = json.loads((tmp_path / STATE).read_text())
    assert on_disk["cutover_at"] == "2026-11-25T12:00:00Z"
    assert sorted(path.name for path in (tmp_path / "loop").iterdir()) == ["state.json"]


@pytest.mark.parametrize("text", ["", "{", "[]", '{"cutover_at": "yesterday"}', '{"runs": {}}'])
def test_an_unreadable_state_file_refuses_and_names_the_file(tmp_path: Path, text: str) -> None:
    path = tmp_path / STATE
    path.parent.mkdir()
    path.write_text(text)
    with pytest.raises(StateError, match=r"state\.json"):
        LoopState.open(tmp_path, T0)
    assert path.read_text() == text


def test_a_missing_state_file_where_the_loop_has_run_refuses(tmp_path: Path) -> None:
    LoopState.open(tmp_path, T0)
    (tmp_path / HEARTBEAT).write_text("{}")
    (tmp_path / STATE).unlink()
    with pytest.raises(StateError, match="missing"):
        LoopState.open(tmp_path, T0 + timedelta(days=1))
    assert not (tmp_path / STATE).exists()


def test_a_first_start_after_start_up_beats_only_is_still_a_first_start(tmp_path: Path) -> None:
    beat = tmp_path / HEARTBEAT
    beat.parent.mkdir()
    beat.write_text('{"step": "start", "cycle": 0}')
    assert may_beat_early(tmp_path)
    assert LoopState.open(tmp_path, T0).cutover_at == T0


def test_start_up_beats_never_overwrite_the_trace_of_a_loop_that_ran_before(
    tmp_path: Path,
) -> None:
    assert may_beat_early(tmp_path)
    LoopState.open(tmp_path, T0)
    (tmp_path / HEARTBEAT).write_text('{"step": null, "cycle": 4}')
    assert may_beat_early(tmp_path)
    (tmp_path / STATE).unlink()
    assert not may_beat_early(tmp_path)
    (tmp_path / HEARTBEAT).write_text("{")
    assert not may_beat_early(tmp_path)
    assert ran_before(tmp_path)


def test_a_loop_that_ran_many_cycles_is_still_known_after_start_up_beats_overwrite_its_heartbeat(
    tmp_path: Path,
) -> None:
    LoopState.open(tmp_path, T0)
    ran = Beacon(tmp_path, lambda: T0, print, 1)
    ran.between(40, "carry")
    assert ran_before(tmp_path)
    for phase in ("sweeping", "recovering"):
        Beacon(tmp_path, lambda: T0, print, 1, resumed=ran_before(tmp_path)).starting(phase)
        found = json.loads((tmp_path / HEARTBEAT).read_text())
        assert (found["step"], found["resumed"]) == ("start", True)
        assert ran_before(tmp_path)
    (tmp_path / STATE).unlink()
    assert not may_beat_early(tmp_path)
    with pytest.raises(StateError, match="missing"):
        LoopState.open(tmp_path, T0 + timedelta(days=1))


def test_start_up_beats_over_no_earlier_loop_are_not_marked_resumed(tmp_path: Path) -> None:
    Beacon(tmp_path, lambda: T0, print, 1, resumed=ran_before(tmp_path)).starting("sweeping")
    assert "resumed" not in json.loads((tmp_path / HEARTBEAT).read_text())
    assert not ran_before(tmp_path)


def test_step_failures_double_from_thirty_seconds_to_an_hour_and_survive_a_restart(
    tmp_path: Path,
) -> None:
    state = LoopState.open(tmp_path, T0)
    waits = []
    for number in range(1, 10):
        failed = state.step_failed(RUN, T0)
        assert failed.count == number
        waits.append((failed.not_before - T0).total_seconds())
        state = LoopState.open(tmp_path, T0)
        held = state.step(RUN)
        assert held is not None
        assert (held.count, held.not_before) == (number, failed.not_before)
    assert waits == [30, 60, 120, 240, 480, 960, 1920, 3600, 3600]
    assert waits == [backoff(n).total_seconds() for n in range(1, 10)]
    state.step_ok(RUN)
    assert state.step(RUN) is None
    assert LoopState.open(tmp_path, T0).step(RUN) is None


def test_publish_failures_count_per_request_and_one_success_clears_them(tmp_path: Path) -> None:
    state = LoopState.open(tmp_path, T0)
    asked = T0 - timedelta(minutes=5)
    first = state.publish_failed(RUN, asked, T0, backoff, stuck=False)
    second = state.publish_failed(RUN, asked, T0, backoff, stuck=False)
    assert (first.count, second.count) == (1, 2)
    assert second.not_before == T0 + timedelta(seconds=60)
    renewed = state.publish_failed(RUN, T0, T0, backoff, stuck=False)
    assert renewed.count == 1
    state.publish_ok(RUN)
    assert state.publish(RUN) is None
    assert json.loads((tmp_path / STATE).read_text())["runs"] == {}


def test_a_stuck_publish_is_new_once_and_a_wait_after_a_stuck_one_is_not(tmp_path: Path) -> None:
    state = LoopState.open(tmp_path, T0)
    asked = T0 - timedelta(minutes=5)
    flags = [
        state.publish_failed(RUN, asked, T0, hold(3600), stuck=True).newly_stuck for _ in range(3)
    ]
    assert flags == [True, False, False]
    other = state.publish_failed("b" * 32, asked, T0, hold(3600), stuck=True)
    assert other.newly_stuck


def test_a_restart_tries_a_stuck_publish_at_once_and_leaves_the_rest_waiting(
    tmp_path: Path,
) -> None:
    state = LoopState.open(tmp_path, T0)
    asked = T0 - timedelta(minutes=5)
    other = "b" * 32
    state.publish_failed(RUN, asked, T0, hold(3600), stuck=True)
    state.publish_failed(RUN, asked, T0, hold(3600), stuck=True)
    state.publish_failed(other, asked, T0, hold(3600), stuck=False)
    state.step_failed(RUN, T0)
    later = T0 + timedelta(minutes=5)
    reopened = LoopState.open(tmp_path, later)
    held = reopened.publish(RUN)
    assert held is not None
    assert (held.count, held.stuck, held.not_before) == (2, True, later)
    assert held.request_at == asked
    waiting = reopened.publish(other)
    assert waiting is not None
    assert waiting.not_before == T0 + timedelta(hours=1)
    step = reopened.step(RUN)
    assert step is not None
    assert step.not_before == T0 + backoff(1)


def test_runs_that_are_gone_are_forgotten(tmp_path: Path) -> None:
    state = LoopState.open(tmp_path, T0)
    state.step_failed(RUN, T0)
    state.step_failed("b" * 32, T0)
    state.keep({RUN})
    assert state.step("b" * 32) is None
    assert state.step(RUN) is not None
    assert list(json.loads((tmp_path / STATE).read_text())["runs"]) == [RUN]


def test_the_store_has_a_loop_lock_beside_its_other_locks(tmp_path: Path) -> None:
    scratch = LocalStore(tmp_path).scratch
    assert scratch.loop_lock() == tmp_path / "loop.lock"
    assert scratch.loop_lock() != scratch.worker_lock()
