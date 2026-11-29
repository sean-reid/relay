import json
import threading
from datetime import timedelta
from typing import Any

import pytest
from botocore.exceptions import ConnectionClosedError

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, damage, damage_run, submit_run
from relay_domain.events import StaleVersionError
from relay_domain.questions import AskedQuestion, Asker, Question, QuestionKind, raised
from relay_store.dynamo import DynamoRecords
from relay_store.errors import (
    AlreadyAnsweredError,
    DamagedQuestionError,
    InvalidCursorError,
    UnknownQuestionError,
    UnknownRunError,
)
from relay_store.local import LocalStore
from relay_store.question_rules import MAX_ASKED
from relay_store.records import Records


def make(
    run_id: str,
    task: str = "rust-implementation",
    number: int = 1,
    position: int = 1,
    minutes: int = 0,
) -> Question:
    return raised(
        AskedQuestion(
            kind=QuestionKind.CONFLICT, text=f"{task} {number}.{position}?", choices=("A", "B")
        ),
        run_id=run_id,
        task_id=task,
        attempt_id=f"{task}-{number}",
        number=number,
        position=position,
        asked_by=Asker.WORKER,
        at=T0 + timedelta(minutes=minutes),
    )


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_questions_are_stored_together_and_listed_oldest_first(
    records: Records, run_id: str
) -> None:
    later, earlier = make(run_id, minutes=5), make(run_id, position=2, minutes=1)
    assert records.questions(run_id) == ()
    records.ask([later, earlier])
    assert records.questions(run_id) == (earlier, later)


def test_asking_again_changes_nothing(records: Records, run_id: str) -> None:
    first = make(run_id)
    records.ask([first])
    answered = records.answer_question(first, "A", OWNER, T0)
    records.ask([first, make(run_id, position=2)])
    assert records.questions(run_id) == (answered, make(run_id, position=2))
    records.ask([])


def test_asking_for_an_unknown_run_is_refused(records: Records) -> None:
    with pytest.raises(UnknownRunError):
        records.ask([make("0194f5a0-0000-7000-8000-000000000009")])
    with pytest.raises(UnknownRunError):
        records.questions("0194f5a0-0000-7000-8000-000000000009")


def test_one_call_asks_for_one_run(records: Records, bundle: Bundle, run_id: str) -> None:
    other = submit_run(records, bundle, key="key-2")
    with pytest.raises(ValueError, match="one run"):
        records.ask([make(run_id), make(other)])
    assert records.questions(run_id) == records.questions(other) == ()


def test_an_answer_is_stored_with_who_and_when(records: Records, run_id: str) -> None:
    asked = make(run_id)
    records.ask([asked])
    done = records.answer_question(asked, "Use A.", OWNER, T0 + timedelta(hours=1))
    assert (done.answer, done.answered_by, done.version) == ("Use A.", OWNER, 1)
    assert done.answered_at == T0 + timedelta(hours=1)
    assert not done.pending
    assert records.questions(run_id) == (done,)


def test_a_second_answer_is_refused_and_the_first_stands(records: Records, run_id: str) -> None:
    asked = make(run_id)
    records.ask([asked])
    first = records.answer_question(asked, "Use A.", OWNER, T0)
    with pytest.raises(AlreadyAnsweredError):
        records.answer_question(asked, "Use B.", OWNER, T0)
    with pytest.raises(AlreadyAnsweredError):
        records.answer_question(first, "Use B.", OWNER, T0)
    assert records.questions(run_id) == (first,)


def test_an_answer_at_another_version_is_stale(records: Records, run_id: str) -> None:
    asked = make(run_id)
    records.ask([asked])
    with pytest.raises(StaleVersionError) as raised_error:
        records.answer_question(asked.model_copy(update={"version": 3}), "A", OWNER, T0)
    assert (raised_error.value.expected, raised_error.value.actual) == (3, 0)
    assert records.questions(run_id) == (asked,)


def test_an_answer_to_an_unknown_question_is_refused(records: Records, run_id: str) -> None:
    with pytest.raises(UnknownQuestionError):
        records.answer_question(make(run_id), "A", OWNER, T0)


def test_an_answer_of_more_than_2000_characters_is_refused(records: Records, run_id: str) -> None:
    asked = make(run_id)
    records.ask([asked])
    with pytest.raises(ValueError, match="at most 2000"):
        records.answer_question(asked, "x" * 2001, OWNER, T0)
    assert records.questions(run_id) == (asked,)


def test_pending_questions_span_runs_oldest_first_and_leave_out_answered(
    records: Records, bundle: Bundle
) -> None:
    runs = [submit_run(records, bundle, key=f"key-{n}") for n in range(4)]
    asked = [
        make(run, minutes=minutes) for run, minutes in zip(runs, (30, 10, 20, 40), strict=True)
    ]
    extra = make(runs[1], position=2, minutes=15)
    for question in (*asked, extra):
        records.ask([question])
    records.answer_question(asked[2], "A", OWNER, T0)

    everything = records.pending_questions(50)
    assert everything.questions == (asked[1], extra, asked[0], asked[3])
    assert everything.next is None

    first = records.pending_questions(3)
    assert first.questions == (asked[1], extra, asked[0])
    assert first.next is not None
    last = records.pending_questions(3, first.next)
    assert (last.questions, last.next) == ((asked[3],), None)
    assert records.pending_questions(1).questions == (asked[1],)


def test_a_page_with_no_pending_question_is_empty(records: Records, run_id: str) -> None:
    asked = make(run_id)
    records.ask([asked])
    records.answer_question(asked, "A", OWNER, T0)
    page = records.pending_questions()
    assert (page.questions, page.next) == ((), None)


@pytest.mark.parametrize("cursor", ["", "not a cursor", "e30="])
def test_a_forged_cursor_is_refused(records: Records, cursor: str) -> None:
    with pytest.raises(InvalidCursorError):
        records.pending_questions(5, cursor)


def test_a_limit_out_of_range_is_refused(records: Records) -> None:
    for limit in (0, 201):
        with pytest.raises(ValueError, match="limit is 1 to"):
            records.pending_questions(limit)


def test_two_answers_at_once_leave_one_winner(
    dynamo: DynamoRecords, rival_dynamodb: object, table: str, bundle: Bundle
) -> None:
    rival = DynamoRecords(table, rival_dynamodb)  # type: ignore[arg-type]
    run_id = submit_run(dynamo, bundle)
    asked = make(run_id)
    dynamo.ask([asked])
    start = threading.Barrier(2)
    outcomes: list[object] = []

    def answer(store: DynamoRecords, text: str) -> None:
        start.wait()
        try:
            outcomes.append(store.answer_question(asked, text, OWNER, T0))
        except AlreadyAnsweredError as error:
            outcomes.append(error)

    threads = [
        threading.Thread(target=answer, args=(dynamo, "from one")),
        threading.Thread(target=answer, args=(rival, "from two")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [item for item in outcomes if isinstance(item, Question)]
    assert len(winners) == 1
    assert sum(isinstance(item, AlreadyAnsweredError) for item in outcomes) == 1
    assert dynamo.questions(run_id) == (winners[0],)
    assert dynamo.pending_questions().questions == ()


def test_one_question_is_read_by_id(records: Records, run_id: str) -> None:
    first, second = make(run_id), make(run_id, position=2, minutes=1)
    records.ask([first, second])
    assert records.question(run_id, second.question_id) == second
    done = records.answer_question(first, "A", OWNER, T0)
    assert records.question(run_id, first.question_id) == done
    assert records.question(run_id, "no-such-question") is None


def test_a_question_that_does_not_load_is_an_error_not_a_miss(
    records: Records, run_id: str
) -> None:
    asked = make(run_id)
    records.ask([asked])
    damage(records, asked)
    with pytest.raises(DamagedQuestionError, match="damaged"):
        records.question(run_id, asked.question_id)


@pytest.mark.parametrize(
    "question_id", ["", "\x00", "a\x00b", "../x", "UPPER-1-1", "a/b", "-a-1-1", "x" * 81, "\u00e9"]
)
def test_an_id_no_question_can_have_is_a_miss_not_an_error(
    records: Records, run_id: str, question_id: str
) -> None:
    assert records.question(run_id, question_id) is None


def test_runs_are_read_together_by_id(records: Records, bundle: Bundle, run_id: str) -> None:
    other = submit_run(records, bundle, key="key-2")
    found = records.runs_by_id([run_id, other, run_id, "0194f5a0-0000-7000-8000-000000000009"])
    assert found == {run_id: records.run(run_id), other: records.run(other)}
    assert records.runs_by_id([]) == {}


def test_a_run_record_that_does_not_load_is_left_out_of_the_batch(
    records: Records, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    damage_run(records, run_id)
    assert records.runs_by_id([run_id, other]) == {other: records.run(other)}


def test_runs_lists_runs_only_while_questions_are_pending(
    records: Records, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    records.ask([make(run_id)])
    records.ask([make(other)])
    assert {run.run_id for run in records.runs().runs} == {run_id, other}
    assert {q.run_id for q in records.pending_questions().questions} == {run_id, other}


def test_a_runs_cursor_is_refused_by_the_questions_and_the_other_way_round(
    records: Records, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2", at=T0 + timedelta(minutes=1))
    records.ask([make(run_id, minutes=1)])
    records.ask([make(other, minutes=2)])
    runs_cursor = records.runs(1).next
    questions_cursor = records.pending_questions(1).next
    assert runs_cursor is not None
    assert questions_cursor is not None
    with pytest.raises(InvalidCursorError):
        records.pending_questions(1, runs_cursor)
    with pytest.raises(InvalidCursorError):
        records.runs(1, questions_cursor)


def test_a_question_cannot_be_answered_into_another_run(
    records: Records, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    asked = make(run_id)
    records.ask([asked])
    with pytest.raises(UnknownQuestionError):
        records.answer_question(asked.model_copy(update={"run_id": other}), "A", OWNER, T0)
    assert records.questions(other) == ()
    assert records.questions(run_id) == (asked,)


def test_one_ask_takes_99_questions_and_refuses_more(records: Records, run_id: str) -> None:
    many = [make(run_id, position=place) for place in range(1, 101)]
    with pytest.raises(ValueError, match="at most 99 questions"):
        records.ask(many)
    assert records.questions(run_id) == ()
    records.ask(many[:99])
    assert len(records.questions(run_id)) == 99
    assert MAX_ASKED == 99


def test_two_answers_at_once_leave_one_winner_on_the_file_store(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = submit_run(store, bundle)
    asked = make(run_id)
    store.ask([asked])
    rival = LocalStore(store.root)
    start = threading.Barrier(2)
    outcomes: list[object] = []

    def answer(held: LocalStore, text: str) -> None:
        start.wait()
        try:
            outcomes.append(held.answer_question(asked, text, OWNER, T0))
        except AlreadyAnsweredError as error:
            outcomes.append(error)

    threads = [
        threading.Thread(target=answer, args=(store, "one")),
        threading.Thread(target=answer, args=(rival, "two")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [item for item in outcomes if isinstance(item, Question)]
    assert len(winners) == 1
    assert sum(isinstance(item, AlreadyAnsweredError) for item in outcomes) == 1
    assert store.questions(run_id) == (winners[0],)


class LosesTheReply:
    """A client whose first transaction lands and then reports a dropped connection."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.lost = False

    def transact_write_items(self, **request: Any) -> Any:
        done = self.client.transact_write_items(**request)
        if not self.lost:
            self.lost = True
            raise ConnectionClosedError(endpoint_url="http://localhost:8000")
        return done

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)


def test_an_ask_whose_reply_was_lost_is_a_success_and_writes_once(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    records = DynamoRecords(table, LosesTheReply(dynamodb))  # type: ignore[arg-type]
    run_id = submit_run(DynamoRecords(table, dynamodb), bundle)
    asked = make(run_id)
    records.ask([asked, make(run_id, position=2)])
    assert [q.question_id for q in records.questions(run_id)] == [
        asked.question_id,
        make(run_id, position=2).question_id,
    ]


def test_an_answer_whose_reply_was_lost_is_a_success_with_one_winner(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    plain = DynamoRecords(table, dynamodb)
    run_id = submit_run(plain, bundle)
    asked = make(run_id)
    plain.ask([asked])
    losing = DynamoRecords(table, LosesTheReply(dynamodb))  # type: ignore[arg-type]
    done = losing.answer_question(asked, "Use A.", OWNER, T0)
    assert plain.questions(run_id) == (done,)
    with pytest.raises(AlreadyAnsweredError):
        plain.answer_question(asked, "Use B.", OWNER, T0)


def test_a_damaged_question_is_left_out_named_and_cannot_be_answered(
    records: Records, run_id: str
) -> None:
    sound, broken = make(run_id, position=1), make(run_id, position=2, minutes=1)
    records.ask([sound, broken])
    damage(records, broken)
    assert records.questions(run_id) == (sound,)
    assert records.damaged_questions(run_id) == (broken.question_id,)
    page = records.pending_questions()
    assert page.questions == (sound,)
    assert page.damaged == ((run_id, broken.question_id),)
    with pytest.raises(
        DamagedQuestionError, match=f"question {broken.question_id} of run {run_id} is damaged"
    ):
        records.answer_question(broken, "A", OWNER, T0)
    assert records.answer_question(sound, "A", OWNER, T0).answer == "A"


def test_a_stored_choice_longer_than_80_characters_does_not_load(
    records: Records, run_id: str
) -> None:
    sound, long = make(run_id, position=1), make(run_id, position=2, minutes=1)
    records.ask([sound, long])
    stored = json.loads(long.model_dump_json())
    stored["choices"] = ["x" * 81]
    damage(records, long, json.dumps(stored))
    assert records.questions(run_id) == (sound,)
    assert records.damaged_questions(run_id) == (long.question_id,)
    assert records.pending_questions().damaged == ((run_id, long.question_id),)
