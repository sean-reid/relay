"""A refusal that attempts running at the same time may have caused does not pause the store."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.notices import FileNotifier
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from relay_worker.month_hold import SHARED_REASON, MonthHold

NOW = datetime(2026, 11, 20, tzinfo=UTC)
MONTH = "2026-11"
LIMIT = 10**9


def hold_of(tmp_path: Path, reserved: list[int]) -> tuple[MonthHold, Callable[[], bool]]:
    control = file_backend(tmp_path).control
    hold = MonthHold(
        control,
        FileNotifier(tmp_path),
        tmp_path / "loop" / "notices.jsonl",
        LIMIT,
        1,
        lambda month: LIMIT,
        lambda line: None,
        lambda month: reserved[0],
    )
    return hold, lambda: control.store_control().paused


def test_a_refusal_while_another_attempt_holds_funds_is_not_remembered(
    tmp_path: Path, store: LocalStore, submit_one: Callable[..., str]
) -> None:
    run = store.run(submit_one())
    reserved = [5 * 10**8]
    hold, paused = hold_of(tmp_path, reserved)
    assert hold.refused(MONTH) is False
    held = hold(run, NOW)
    assert held is not None
    assert held.reason == SHARED_REASON
    assert not paused()


def test_a_refusal_with_nothing_else_held_pauses_the_store_for_the_month(
    tmp_path: Path, store: LocalStore, submit_one: Callable[..., str]
) -> None:
    run = store.run(submit_one())
    hold, paused = hold_of(tmp_path, [0])
    assert hold.refused(MONTH) is True
    held = hold(run, NOW)
    assert held is not None
    assert held.reason != SHARED_REASON
    assert paused()
