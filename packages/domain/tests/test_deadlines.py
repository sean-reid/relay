from datetime import UTC, datetime, timedelta
from itertools import combinations, permutations

import pytest

from relay_domain.deadlines import effective_deadline, expired, waited
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import (
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    QuestionState,
    raised,
)

T0 = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
RUN = "0194f5a0-0000-7000-8000-000000000001"
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
HOURS = 24


def at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def question(start: int, end: int | None = None, number: int = 1) -> Question:
    found = raised(
        AskedQuestion(kind=QuestionKind.OTHER, text="which one?"),
        run_id=RUN,
        task_id="api",
        attempt_id="api-1",
        number=number,
        position=1,
        asked_by=Asker.WORKER,
        at=at(start),
    )
    if end is None:
        return found
    return found.model_copy(
        update={
            "state": QuestionState.ANSWERED,
            "answer": "this",
            "answered_by": OWNER,
            "answered_at": at(end),
        }
    )


def minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


@pytest.mark.parametrize(
    ("spans", "now", "expected"),
    [
        ([], 100, 0),
        ([(10, 20)], 100, 10),
        ([(10, 20), (15, 30)], 100, 20),
        ([(10, 50), (20, 30)], 100, 40),
        ([(10, 20), (30, 45)], 100, 25),
        ([(10, 20), (20, 30)], 100, 20),
        ([(10, 60)], 40, 30),
        ([(50, 60)], 40, 0),
        ([(30, 10)], 100, 0),
        ([(30, 30)], 100, 0),
    ],
)
def test_waited_is_the_union_of_the_answered_waits(
    spans: list[tuple[int, int]], now: int, expected: int
) -> None:
    found = [question(a, b, number=i + 1) for i, (a, b) in enumerate(spans)]
    assert minutes(waited(found, at(now))) == expected


def test_a_pending_question_waits_until_now() -> None:
    assert minutes(waited([question(10)], at(25))) == 15
    assert minutes(waited([question(10), question(12, 20, 2)], at(25))) == 15
    assert waited([question(40)], at(25)) == timedelta(0)


def test_a_pending_question_grows_the_wait_one_for_one_and_never_expires() -> None:
    held = [question(10)]
    for now in range(10, HOURS * 60 * 3, 7):
        assert waited(held, at(now)) == timedelta(minutes=now - 10)
        assert not expired(T0, HOURS, held, at(now))
        assert effective_deadline(T0, HOURS, held, at(now)) == at(HOURS * 60 + now - 10)


def test_a_question_asked_after_now_does_not_stop_the_clock() -> None:
    late = [question(HOURS * 60 + 30)]
    assert expired(T0, HOURS, late, at(HOURS * 60))
    assert not expired(T0, HOURS, late, at(HOURS * 60 - 1))
    assert not expired(T0, HOURS, [*late, question(10)], at(HOURS * 60 + 5))


GRID = range(0, 13, 3)
SPANS = [(a, b) for a in GRID for b in GRID if a < b]


def test_the_union_does_not_depend_on_order_and_ignores_a_question_inside_another() -> None:
    now = at(100)
    for pair in combinations(SPANS, 3):
        found = [question(a, b, i + 1) for i, (a, b) in enumerate(pair)]
        base = waited(found, now)
        for order in permutations(found):
            assert waited(order, now) == base
        for outer in pair:
            for inner in SPANS:
                if outer[0] <= inner[0] and inner[1] <= outer[1]:
                    extra = question(inner[0], inner[1], 9)
                    assert waited([*found, extra], now) == base


def test_two_disjoint_waits_add() -> None:
    a, b = question(10, 20), question(40, 70, 2)
    assert waited([a, b], at(100)) == waited([a], at(100)) + waited([b], at(100))


def test_without_questions_the_deadline_is_the_submitted_time_plus_the_hours() -> None:
    assert effective_deadline(T0, HOURS, [], at(5)) == T0 + timedelta(hours=HOURS)
    assert not expired(T0, HOURS, [], T0 + timedelta(hours=HOURS) - timedelta(seconds=1))
    assert expired(T0, HOURS, [], T0 + timedelta(hours=HOURS))


def test_the_deadline_is_the_same_each_time_it_is_computed() -> None:
    held = [question(10, 50), question(30, 90, 2)]
    first = effective_deadline(T0, HOURS, held, at(200))
    assert effective_deadline(T0, HOURS, held, at(200)) == first
    assert first == T0 + timedelta(hours=HOURS, minutes=80)


def test_a_wait_moves_the_expiry_by_its_length() -> None:
    held = [question(10, 70)]
    edge = T0 + timedelta(hours=HOURS, minutes=60)
    assert not expired(T0, HOURS, held, edge - timedelta(seconds=1))
    assert expired(T0, HOURS, held, edge)
