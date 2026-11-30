from datetime import UTC, datetime, timedelta
from itertools import product
from uuid import uuid4

import pytest

from relay_domain.control import Span
from relay_domain.deadlines import effective_deadline, expired, pause_spans, waited
from relay_domain.events import Actor, ActorKind, Event, transition
from relay_domain.questions import (
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    QuestionState,
    raised,
)
from relay_domain.states import AttemptState, RunState, TaskState

RUN = "0194f5a0-0000-7000-8000-000000000001"
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="controller-1")
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
NO_HOLDS: list[Span] = []
T0 = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
HOURS = 24


def at(minute: int) -> datetime:
    return T0 + timedelta(minutes=minute)


def minutes(delta: timedelta) -> int:
    return int(delta.total_seconds() // 60)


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


def hold(start: int, end: int | None = None) -> Span:
    return (at(start), None if end is None else at(end))


@pytest.mark.parametrize(
    ("holds", "now", "expected"),
    [
        ([(10, 20)], 100, 10),
        ([(10, 20), (20, 30)], 100, 20),
        ([(10, 20), (30, 45)], 100, 25),
        ([(10, 30), (20, 40)], 100, 30),
        ([(10, None)], 25, 15),
        ([(10, None), (12, 20)], 25, 15),
        ([(10, 60)], 40, 30),
        ([(50, 60)], 40, 0),
        ([(30, 10)], 100, 0),
        ([(30, 30)], 100, 0),
    ],
)
def test_waited_counts_a_hold_from_its_start_to_its_end_or_to_now(
    holds: list[tuple[int, int | None]], now: int, expected: int
) -> None:
    assert minutes(waited([], at(now), [hold(a, b) for a, b in holds])) == expected


def test_a_hold_inside_a_question_adds_nothing() -> None:
    asked = [question(10, 50)]
    assert waited(asked, at(100), [hold(20, 30)]) == waited(asked, at(100))
    assert minutes(waited(asked, at(100), [hold(20, 30)])) == 40


def test_a_question_inside_a_hold_adds_nothing() -> None:
    held = [hold(10, 50)]
    assert waited([question(20, 30)], at(100), held) == waited([], at(100), held)
    assert minutes(waited([question(20, 30)], at(100), held)) == 40


def test_partly_overlapping_question_and_hold_count_the_overlap_once() -> None:
    assert minutes(waited([question(10, 30)], at(100), [hold(20, 50)])) == 40
    assert minutes(waited([question(20, 50)], at(100), [hold(10, 30)])) == 40


def test_a_question_and_a_hold_that_touch_add_without_a_gap_or_a_double_count() -> None:
    assert minutes(waited([question(10, 20)], at(100), [hold(20, 35)])) == 25
    assert minutes(waited([question(20, 35)], at(100), [hold(10, 20)])) == 25


def test_an_open_hold_and_a_pending_question_count_from_the_earlier_start() -> None:
    assert minutes(waited([question(15)], at(40), [hold(10)])) == 30
    assert minutes(waited([question(10)], at(40), [hold(15)])) == 30


def test_no_holds_gives_what_the_questions_alone_give() -> None:
    asked = [question(10, 30), question(20, 60, 2), question(80, number=3)]
    for now in range(0, 150, 10):
        assert waited(asked, at(now), ()) == waited(asked, at(now))
        assert waited(asked, at(now), NO_HOLDS) == waited(asked, at(now))
        assert effective_deadline(T0, HOURS, asked, at(now), ()) == effective_deadline(
            T0, HOURS, asked, at(now)
        )
        assert expired(T0, HOURS, asked, at(now), ()) is expired(T0, HOURS, asked, at(now))


NOW = 12
GRID = range(0, NOW + 1, 4)
INTERVALS = [(a, b) for a in GRID for b in GRID if a < b]


def covered(question_spans: list[tuple[int, int]], hold_spans: list[tuple[int, int | None]]) -> int:
    counted: set[int] = set()
    for first, last in question_spans:
        counted.update(range(first, last))
    for first, end in hold_spans:
        counted.update(range(first, NOW if end is None else end))
    return len(counted)


def test_waited_matches_a_minute_by_minute_count_over_every_small_arrangement() -> None:
    now = at(NOW)
    choices: list[list[tuple[int, int | None]]] = [[]]
    choices += [[(a, b)] for a, b in INTERVALS]
    choices += [[(a, None)] for a in GRID]
    waits: list[list[tuple[int, int]]] = [[]]
    waits += [[span] for span in INTERVALS]
    for asked, held in product(waits, choices):
        found = [question(a, b, i + 1) for i, (a, b) in enumerate(asked)]
        holds = [hold(a, b) for a, b in held]
        assert minutes(waited(found, now, holds)) == covered(asked, held)
        assert waited(found, now, reversed(holds)) == waited(found, now, holds)


def test_a_hold_that_starts_before_submission_does_not_move_the_deadline_for_that_time() -> None:
    submitted = at(60)
    plain = submitted + timedelta(hours=HOURS)
    assert effective_deadline(submitted, HOURS, [], at(200), [hold(0, 30)]) == plain
    assert effective_deadline(submitted, HOURS, [], at(200), [hold(0, 90)]) == plain + timedelta(
        minutes=30
    )
    assert effective_deadline(submitted, HOURS, [], at(100), [hold(0)]) == plain + timedelta(
        minutes=40
    )


def test_a_hold_moves_the_expiry_by_its_length() -> None:
    edge = T0 + timedelta(hours=HOURS, minutes=45)
    holds = [hold(10, 55)]
    assert not expired(T0, HOURS, [], edge - timedelta(seconds=1), holds)
    assert expired(T0, HOURS, [], edge, holds)


def test_an_open_hold_blocks_expiry_however_late_it_is() -> None:
    for now in range(10, HOURS * 60 * 3, 11):
        assert not expired(T0, HOURS, [], at(now), [hold(10)])
    assert expired(T0, HOURS, [], at(HOURS * 60), [])


def test_a_hold_that_starts_after_now_does_not_stop_the_clock() -> None:
    late = [hold(HOURS * 60 + 30)]
    assert expired(T0, HOURS, [], at(HOURS * 60), late)
    assert not expired(T0, HOURS, [], at(HOURS * 60 - 1), late)


def test_an_open_hold_that_began_before_submission_still_blocks_expiry() -> None:
    assert not expired(at(60), HOURS, [], at(60 + HOURS * 60 + 500), [hold(0)])


def test_the_hold_and_the_question_waiting_at_once_do_not_double_the_extension() -> None:
    asked = [question(10, 70)]
    holds = [hold(10, 70)]
    assert effective_deadline(T0, HOURS, asked, at(200), holds) == T0 + timedelta(
        hours=HOURS, minutes=60
    )


def run_events(*steps: tuple[RunState, int]) -> list[Event]:
    events: list[Event] = []
    current = RunState.QUEUED
    for version, (target, minute) in enumerate(steps):
        moved, _, event = transition(
            current=current,
            target=target,
            version=version,
            expected_version=version,
            event_id=uuid4(),
            at=at(minute),
            actor=CONTROLLER,
            run_id=RUN,
            input_revision="a" * 64,
            rationale="because",
        )
        events.append(event)
        current = moved
    return events


def test_a_run_that_never_paused_has_no_spans() -> None:
    log = run_events((RunState.RUNNING, 1), (RunState.VERIFYING, 5))
    assert pause_spans(log) == ()
    assert pause_spans([]) == ()


def test_each_pause_and_resume_makes_a_closed_span() -> None:
    log = run_events(
        (RunState.RUNNING, 1),
        (RunState.PAUSED, 10),
        (RunState.QUEUED, 25),
        (RunState.RUNNING, 26),
        (RunState.VERIFYING, 30),
        (RunState.PAUSED, 40),
        (RunState.CANCELLED, 70),
    )
    assert pause_spans(log) == ((at(10), at(25)), (at(40), at(70)))


def test_a_run_still_paused_has_an_open_span() -> None:
    log = run_events((RunState.RUNNING, 1), (RunState.PAUSED, 10))
    assert pause_spans(log) == ((at(10), None),)


def test_a_run_paused_from_the_queue_and_waiting_on_the_owner_before_it() -> None:
    log = run_events(
        (RunState.RUNNING, 1),
        (RunState.NEEDS_INPUT, 5),
        (RunState.PAUSED, 8),
        (RunState.QUEUED, 20),
    )
    assert pause_spans(log) == ((at(8), at(20)),)


def test_events_of_tasks_and_attempts_are_not_run_moves() -> None:
    run_log = run_events((RunState.RUNNING, 1), (RunState.PAUSED, 10))
    _, _, task_event = transition(
        current=TaskState.READY,
        target=TaskState.RUNNING,
        version=0,
        expected_version=0,
        event_id=uuid4(),
        at=at(12),
        actor=CONTROLLER,
        run_id=RUN,
        input_revision="a" * 64,
        rationale="because",
        task_id="api",
    )
    _, _, attempt_event = transition(
        current=AttemptState.CLAIMED,
        target=AttemptState.RUNNING,
        version=0,
        expected_version=0,
        event_id=uuid4(),
        at=at(13),
        actor=CONTROLLER,
        run_id=RUN,
        input_revision="a" * 64,
        rationale="because",
        task_id="api",
        attempt_id="api-1",
    )
    assert pause_spans([*run_log, task_event, attempt_event]) == ((at(10), None),)


def test_the_order_the_events_arrive_in_does_not_matter() -> None:
    log = run_events((RunState.RUNNING, 1), (RunState.PAUSED, 10), (RunState.QUEUED, 25))
    assert pause_spans(reversed(log)) == pause_spans(log) == ((at(10), at(25)),)


def test_the_spans_of_a_run_feed_its_deadline() -> None:
    log = run_events(
        (RunState.RUNNING, 1),
        (RunState.PAUSED, 10),
        (RunState.QUEUED, 70),
        (RunState.RUNNING, 71),
    )
    holds = pause_spans(log)
    assert effective_deadline(T0, HOURS, [], at(200), holds) == T0 + timedelta(
        hours=HOURS, minutes=60
    )


def test_a_closed_hold_blocks_expiry_only_until_it_ends() -> None:
    edge = HOURS * 60
    holds = [hold(edge - 10, edge + 30)]
    assert not expired(T0, HOURS, [], at(edge), holds)
    assert not expired(T0, HOURS, [], at(edge + 29), holds)
    assert not expired(T0, HOURS, [], at(edge + 39), holds)
    assert expired(T0, HOURS, [], at(edge + 40), holds)


def test_a_leave_from_paused_with_no_entry_event_opens_nothing() -> None:
    log = run_events((RunState.RUNNING, 1), (RunState.PAUSED, 10), (RunState.QUEUED, 25))
    assert pause_spans(log[2:]) == ()


def test_two_events_of_one_version_make_one_span_per_pair_in_the_order_given() -> None:
    log = run_events((RunState.RUNNING, 1), (RunState.PAUSED, 10), (RunState.QUEUED, 25))
    same = log[1].model_copy(update={"new_version": log[2].new_version})
    spans = pause_spans([log[0], same, log[2]])
    assert spans == ((at(10), at(25)),)
    assert pause_spans([log[0], log[2], same]) == ((at(10), None),)
