"""What the month hold remembers across a restart, and what it never lifts."""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from loop_cycles import (
    OWNER,
    backend_of,
    cycles,
    mid_machine,
    mid_submitter,
    month_notices,
)
from loop_harness import Machine, ask

from relay_controller.notices import FileNotifier, Notice
from relay_domain.control import StoreControl
from relay_gateway.fake_provider import FakeUpstream
from relay_store.local import LocalStore
from relay_store.local_control import LocalControl
from relay_worker.month_hold import HOLD_FILE, MONTH_ACTOR, held_for_month, month_reason

LIMIT = Decimal("0.03")
ONE_ATTEMPT = Decimal("0.0215")
LARGER = Decimal("50")


@pytest.fixture
def machine(
    store: LocalStore, upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> Machine:
    return mid_machine(store, upstream, monkeypatch)


@pytest.fixture
def three(tmp_path: Path, store: LocalStore) -> tuple[str, str, str]:
    submit = mid_submitter(tmp_path, store)
    return submit("one"), submit("two"), submit("three")


def control(machine: Machine) -> StoreControl:
    return backend_of(machine).control.store_control()


def refused_in_flight(machine: Machine) -> None:
    """Hold the store after an attempt's second request was refused for the month's funds, so
    the month's arithmetic still says there is room for the smallest request."""

    def asks_again(call: dict[str, Any]) -> None:
        ask(f"http://127.0.0.1:{call['gateway_port']}", call["env"]["RELAY_ATTEMPT_TOKEN"])

    machine.after_post = asks_again
    cycles(machine, 3, month_limit_usd=LIMIT)
    machine.after_post = lambda call: None
    assert control(machine).changed_by == MONTH_ACTOR
    assert len(machine.worked()) == 1


def test_a_restart_with_the_same_limit_stays_held_and_starts_no_attempt(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    refused_in_flight(machine)
    cycles(machine, 4, month_limit_usd=LIMIT)
    assert len(machine.worked()) == 1
    assert held_for_month(control(machine)) == "2026-11"
    assert len(month_notices(machine)) == 1


def test_a_restart_with_a_larger_limit_resumes_work(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    refused_in_flight(machine)
    cycles(machine, 4, month_limit_usd=LARGER)
    assert len(machine.worked()) > 1
    assert not control(machine).paused


def test_a_restart_in_the_next_month_resumes_work(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    refused_in_flight(machine)
    machine.clock.jump(timedelta(days=21))
    cycles(machine, 3, month_limit_usd=LIMIT)
    assert len(machine.worked()) > 1
    assert machine.evidence(machine.worked()[1])[-1]["month"] == "2026-12"


@pytest.mark.parametrize("damage", ["missing", "garbage", "wrong shape"])
def test_a_missing_or_unreadable_record_leaves_the_rooms_arithmetic_to_decide(
    machine: Machine, three: tuple[str, str, str], damage: str
) -> None:
    refused_in_flight(machine)
    record = machine.store.root / "loop" / HOLD_FILE
    assert record.exists()
    if damage == "missing":
        record.unlink()
    else:
        record.write_text("not json" if damage == "garbage" else '{"month": 3}')
    cycles(machine, 3, month_limit_usd=LIMIT)
    assert len(machine.worked()) > 1


def test_a_release_that_fails_at_the_start_is_tried_again_between_cycles(
    machine: Machine, three: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    refused_in_flight(machine)
    real = LocalControl.set_store
    failures: list[bool] = []

    def flaky(self: LocalControl, paused: bool, actor: Any, at: Any, **kept: Any) -> Any:
        if not paused and not failures:
            failures.append(True)
            raise OSError("disk busy")
        return real(self, paused, actor, at, **kept)

    monkeypatch.setattr(LocalControl, "set_store", flaky)
    cycles(machine, 4, month_limit_usd=LARGER)
    assert failures == [True]
    assert any("was not lifted (OSError)" in line for line in machine.said)
    assert not control(machine).paused
    assert len(machine.worked()) > 1


def test_a_notice_the_file_did_not_keep_is_sent_again(
    machine: Machine, three: tuple[str, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = FileNotifier.notify
    dropped: list[Notice] = []

    def loses_the_first(self: FileNotifier, notice: Notice) -> None:
        if not dropped:
            dropped.append(notice)
            return
        real(self, notice)

    monkeypatch.setattr(FileNotifier, "notify", loses_the_first)
    cycles(machine, 5, month_limit_usd=ONE_ATTEMPT)
    assert [n["reason"] for n in month_notices(machine)] == [month_reason("2026-11")]
    assert dropped


def test_an_owner_pausing_during_the_hold_is_never_lifted_at_the_months_turn(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    def owner_then_next_month(number: int) -> None:
        if number == 3:
            backend_of(machine).control.set_store(True, OWNER, machine.clock.now)
        if number == 5:
            machine.clock.jump(timedelta(days=21))

    cycles(machine, 9, owner_then_next_month, month_limit_usd=ONE_ATTEMPT)
    held = control(machine)
    assert (held.paused, held.changed_by) == (True, OWNER)
    assert len(machine.worked()) == 1


def test_an_owner_pausing_during_the_hold_is_never_lifted_by_a_restart_with_a_larger_limit(
    machine: Machine, three: tuple[str, str, str]
) -> None:
    def owner(number: int) -> None:
        if number == 3:
            backend_of(machine).control.set_store(True, OWNER, machine.clock.now)

    cycles(machine, 4, owner, month_limit_usd=ONE_ATTEMPT)
    cycles(machine, 4, month_limit_usd=LARGER)
    held = control(machine)
    assert (held.paused, held.changed_by) == (True, OWNER)
    assert len(machine.worked()) == 1
