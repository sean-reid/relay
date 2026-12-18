"""A refusal that attempts running at the same time may have caused does not pause the store."""

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.notices import FileNotifier
from relay_store.backend import file_backend
from relay_store.local import LocalStore
from relay_worker.month_hold import MonthHold

NOW = datetime(2026, 11, 20, tzinfo=UTC)
MONTH = "2026-11"
LIMIT = 10**9


def hold_of(tmp_path: Path, settled: list[int]) -> tuple[MonthHold, Callable[[], bool]]:
    control = file_backend(tmp_path).control
    hold = MonthHold(
        control,
        FileNotifier(tmp_path),
        tmp_path / "loop" / "notices.jsonl",
        LIMIT,
        1,
        lambda month: settled[0],
        lambda line: None,
    )
    return hold, lambda: control.store_control().paused


def test_funds_other_attempts_hold_do_not_close_the_month(
    tmp_path: Path, store: LocalStore, submit_one: Callable[..., str]
) -> None:
    run = store.run(submit_one())
    hold, paused = hold_of(tmp_path, [LIMIT // 2])
    assert hold(run, NOW) is None
    assert not paused()


def test_a_refusal_the_settled_spend_explains_pauses_the_store_for_the_month(
    tmp_path: Path, store: LocalStore, submit_one: Callable[..., str]
) -> None:
    run = store.run(submit_one())
    settled = [LIMIT // 2]
    hold, paused = hold_of(tmp_path, settled)
    hold.refused(MONTH)
    assert hold(run, NOW) is not None
    assert paused()
