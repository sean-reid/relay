from functools import partial
from typing import Any

import pytest
from control_fixture import (
    CANCELLED,
    PAUSED,
    PHONE,
    at,
    go,
    race,
)
from reply_fixture import LosesTheReply

from bundle_fixture import Bundle
from records_fixture import OWNER, submit_run
from relay_domain.states import RunState
from relay_store.control import ControlRecords, Decided
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_control import DynamoControl
from relay_store.errors import (
    CancellingError,
    NotLiveError,
)

UNKNOWN_RUN = "0194f5a0-0000-7000-8000-000000000009"


def test_two_pauses_at_once_change_the_control_once(
    control: ControlRecords, rival: ControlRecords, run_id: str
) -> None:
    outcomes = race(
        [
            lambda: control.request(run_id, PAUSED, PHONE, at(1)),
            lambda: rival.request(run_id, PAUSED, OWNER, at(2)),
        ]
    )
    stored = control.control(run_id)
    assert stored is not None
    assert (stored.wanted, stored.version) == (PAUSED, 0)
    assert sorted(isinstance(item, Decided) and item.changed for item in outcomes) == [False, True]
    assert all(isinstance(item, Decided) and item.control == stored for item in outcomes)


def test_a_pause_and_a_cancel_at_once_end_cancelled(
    control: ControlRecords, rival: ControlRecords, run_id: str
) -> None:
    outcomes = race(
        [
            lambda: control.request(run_id, PAUSED, PHONE, at(1)),
            lambda: rival.request(run_id, CANCELLED, OWNER, at(2)),
        ]
    )
    stored = control.control(run_id)
    assert stored is not None
    assert stored.wanted is CANCELLED
    assert all(isinstance(item, Decided | CancellingError) for item in outcomes)
    assert any(isinstance(item, Decided) and item.control == stored for item in outcomes)


def test_eight_pauses_of_the_store_at_once_open_one_span(
    control: ControlRecords, rival: ControlRecords
) -> None:
    outcomes = race(
        [partial((control, rival)[i % 2].set_store, True, PHONE, at(1)) for i in range(8)]
    )
    assert sum(isinstance(item, Decided) and item.changed for item in outcomes) == 1
    stored = control.store_control()
    assert (stored.version, len(stored.spans)) == (1, 1)


def test_a_change_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    plain = DynamoRecords(table, dynamodb)
    run = submit_run(plain, bundle)
    losing = DynamoControl(DynamoRecords(table, LosesTheReply(dynamodb)))  # type: ignore[arg-type]
    decided = losing.request(run, PAUSED, PHONE, at(1))
    assert (decided.changed, decided.control.version) == (True, 0)
    assert DynamoControl(plain).control(run) == decided.control
    assert DynamoControl(plain).request(run, PAUSED, PHONE, at(2)).changed is False


def test_a_store_change_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamodb: Any, table: str
) -> None:
    plain = DynamoControl(DynamoRecords(table, dynamodb))
    losing = DynamoControl(DynamoRecords(table, LosesTheReply(dynamodb)))  # type: ignore[arg-type]
    decided = losing.set_store(True, PHONE, at(1))
    assert (decided.changed, decided.control.version) == (True, 1)
    assert plain.store_control() == decided.control
    assert plain.set_store(True, PHONE, at(2)).changed is False


def test_a_run_that_moved_between_the_read_and_the_write_is_decided_again(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    plain = DynamoRecords(table, dynamodb)
    run = submit_run(plain, bundle)
    go(plain, run, RunState.RUNNING)
    asking = DynamoRecords(table, dynamodb)
    read = asking._run
    reads: list[int] = []

    def moving(run_id: str, deadline: float) -> Any:
        found = read(run_id, deadline)
        if not reads:
            go(plain, run, RunState.FAILED, 2)
        reads.append(1)
        return found

    asking._run = moving  # type: ignore[method-assign]
    with pytest.raises(NotLiveError):
        DynamoControl(asking).request(run, PAUSED, PHONE, at(3))
    assert len(reads) == 2
    assert DynamoControl(plain).control(run) is None
