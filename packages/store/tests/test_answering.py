from datetime import timedelta
from typing import cast

import pytest

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, submit_run
from relay_domain.events import StaleVersionError
from relay_domain.questions import (
    LEGACY_DROP,
    STOP,
    AskedQuestion,
    Asker,
    Question,
    QuestionKind,
    raised,
)
from relay_store.answering import BadAnswerError, checked, find, record
from relay_store.errors import AlreadyAnsweredError, UnknownQuestionError
from relay_store.evidence import EvidenceStore
from relay_store.records import Records


def asked(run_id: str, by: Asker = Asker.WORKER) -> Question:
    return raised(
        AskedQuestion(kind=QuestionKind.STUCK, text="Go on?", choices=("Try again", STOP)),
        run_id=run_id,
        task_id="rust-implementation",
        attempt_id="rust-implementation-1",
        number=1,
        position=1,
        asked_by=by,
        at=T0 + timedelta(minutes=1),
    )


class Broken:
    """Records whose summary cannot be saved."""

    def __init__(self, records: Records) -> None:
        self.records = records

    def __getattr__(self, name: str) -> object:
        if name == "save_summary":
            raise RuntimeError("the table is gone")
        return getattr(self.records, name)


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


@pytest.mark.parametrize("text", ["", "   \n\t", "x" * 2001])
def test_an_answer_that_cannot_be_one_is_refused(text: str) -> None:
    with pytest.raises(BadAnswerError):
        checked(text)


def test_an_answer_of_1_to_2000_characters_is_kept_as_given() -> None:
    for text in (" a ", "x" * 2000, "<b>é</b>\n"):
        assert checked(text) == text


def test_the_question_found_is_pending_and_the_others_are_refused(
    records: Records, run_id: str
) -> None:
    question = asked(run_id)
    records.ask([question])
    assert find(records, run_id, question.question_id) == question
    with pytest.raises(UnknownQuestionError):
        find(records, run_id, "no-such-question")
    records.answer_question(question, "Try again", OWNER, T0)
    with pytest.raises(AlreadyAnsweredError):
        find(records, run_id, question.question_id)


def test_recording_stores_the_answer_says_whether_it_drops_and_refreshes_the_summary(
    records: Records, run_id: str, evidence_s3: EvidenceStore
) -> None:
    kept = asked(run_id, Asker.CONTROLLER)
    records.ask([kept])
    done = record(records, evidence_s3, kept, STOP, OWNER, T0)
    assert (done.drops, done.problem) == (True, None)
    assert done.question.answer == STOP
    assert records.summaries([run_id])[run_id].blocker is None


def test_the_stop_choice_drops_on_a_worker_question_and_the_old_label_does_not(
    records: Records, run_id: str, evidence_s3: EvidenceStore
) -> None:
    first, second = asked(run_id), asked(run_id).model_copy(update={"question_id": "api-1-2"})
    records.ask([first, second])
    assert record(records, evidence_s3, first, STOP, OWNER, T0).drops is True
    assert record(records, evidence_s3, second, LEGACY_DROP, OWNER, T0).drops is False


def test_a_failed_summary_refresh_is_reported_and_the_answer_stands(
    records: Records, run_id: str, evidence_s3: EvidenceStore
) -> None:
    question = asked(run_id)
    records.ask([question])
    done = record(cast(Records, Broken(records)), evidence_s3, question, "Go on", OWNER, T0)
    assert done.problem == "RuntimeError"
    assert records.questions(run_id)[0].answer == "Go on"


def test_the_version_the_caller_read_decides(
    records: Records, run_id: str, evidence_s3: EvidenceStore
) -> None:
    question = asked(run_id)
    records.ask([question])
    with pytest.raises(StaleVersionError):
        record(
            records,
            evidence_s3,
            question.model_copy(update={"version": 2}),
            "Go on",
            OWNER,
            T0,
        )
    assert records.questions(run_id)[0].pending
