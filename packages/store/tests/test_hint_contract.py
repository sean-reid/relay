import threading
from datetime import timedelta

import pytest

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, submit_run
from relay_domain.hints import Hint
from relay_store.errors import UnknownHintError, UnknownRunError
from relay_store.records import Records


def make(run_id: str, number: int = 1, task: str = "api", minutes: int = 0) -> Hint:
    return Hint(
        schema_version="1.0",
        hint_id=f"h-{number:012x}",
        run_id=run_id,
        task_id=task,
        text=f"hint {number}",
        given_by=OWNER,
        given_at=T0 + timedelta(minutes=minutes),
    )


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_hints_are_stored_and_listed_oldest_first(records: Records, run_id: str) -> None:
    later, earlier = make(run_id, 1, minutes=5), make(run_id, 2, minutes=1)
    assert records.hints(run_id) == ()
    records.give_hint(later)
    records.give_hint(earlier)
    assert records.hints(run_id) == (earlier, later)


def test_a_hint_is_kept_with_who_gave_it(records: Records, run_id: str) -> None:
    records.give_hint(make(run_id))
    (stored,) = records.hints(run_id)
    assert (stored.given_by, stored.text, stored.delivered) == (OWNER, "hint 1", False)


def test_a_hint_for_an_unknown_run_is_refused(records: Records) -> None:
    unknown = "0194f5a0-0000-7000-8000-000000000009"
    with pytest.raises(UnknownRunError):
        records.give_hint(make(unknown))
    with pytest.raises(UnknownRunError):
        records.hints(unknown)


def test_delivery_records_the_attempt_and_the_time(records: Records, run_id: str) -> None:
    hint = make(run_id)
    records.give_hint(hint)
    at = T0 + timedelta(hours=1)
    done = records.deliver_hint(hint, "api-2", at)
    assert done is not None
    assert (done.delivered_to, done.delivered_at, done.version) == ("api-2", at, 1)
    assert records.hints(run_id) == (done,)


def test_a_hint_is_delivered_once(records: Records, run_id: str) -> None:
    hint = make(run_id)
    records.give_hint(hint)
    first = records.deliver_hint(hint, "api-2", T0)
    assert records.deliver_hint(hint, "api-3", T0 + timedelta(hours=1)) is None
    assert first is not None
    assert records.hints(run_id) == (first,)


def test_two_callers_delivering_one_hint_leave_one_of_them_with_it(
    records: Records, run_id: str
) -> None:
    hint = make(run_id)
    records.give_hint(hint)
    results: list[Hint | None] = []
    start = threading.Barrier(4)

    def deliver(number: int) -> None:
        start.wait()
        results.append(records.deliver_hint(hint, f"api-{number}", T0))

    threads = [threading.Thread(target=deliver, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(item is not None for item in results) == 1


def test_delivering_an_unknown_hint_is_refused(records: Records, run_id: str) -> None:
    with pytest.raises(UnknownHintError):
        records.deliver_hint(make(run_id), "api-1", T0)
