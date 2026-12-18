"""What runs ask the owner, and the owner's answers. The API records; it never works a run."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from pydantic import Field, StrictInt

from relay_api.deps import Owner, Stores
from relay_api.errors import ApiError
from relay_api.reports import damaged_list, run_questions
from relay_api.runs import DEFAULT_LIMIT, Limit, known_run
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind
from relay_store import held_view
from relay_store.answering import BadAnswerError, checked, find, record
from relay_store.errors import UnknownQuestionError
from relay_store.question_rules import QUESTION_ID

router = APIRouter()


class AnswerBody(Contract):
    answer: Any
    expected_version: StrictInt = Field(ge=0)


@router.get("/questions")
def pending(
    stores: Stores, limit: Limit = DEFAULT_LIMIT, before: str | None = None
) -> dict[str, Any]:
    """Questions waiting for an answer, oldest first, each beside the run that asked it.

    A page can hold no items and still have a `next`: questions whose run is missing or does not
    load are listed in `damaged`. Only a null `next` ends the listing.
    """
    page = stores.records.pending_questions(limit, before)
    runs = stores.records.runs_by_id(list({q.run_id for q in page.questions}))
    orphaned = [(q.run_id, q.question_id) for q in page.questions if q.run_id not in runs]
    return {
        "items": [
            {
                "question": question.model_dump(mode="json"),
                "run": {
                    "run_id": run.run_id,
                    "project_id": run.project_id,
                    "state": run.state.value,
                },
            }
            for question in page.questions
            if (run := runs.get(question.run_id)) is not None
        ],
        "next": page.next,
        "damaged": damaged_list([*page.damaged, *orphaned]),
    }


@router.get("/runs/{run_id}/questions")
def of_run(run_id: str, stores: Stores) -> dict[str, Any]:
    return run_questions(stores, known_run(stores, run_id))


@router.get("/runs/{run_id}/questions/{question_id}/held-out")
def held_out(run_id: str, question_id: str, stores: Stores) -> dict[str, Any]:
    """The held-out tests or output lines behind a stuck question, by failing check. For the
    owner's session only: the answer link never serves them."""
    if QUESTION_ID.fullmatch(question_id) is None:
        raise ApiError(404, "unknown_question", "That run has no such question.")
    run = known_run(stores, run_id)
    try:
        checks = held_view.of_question(stores.records, stores.bundles, run, question_id)
    except UnknownQuestionError:
        raise ApiError(404, "unknown_question", "That run has no such question.") from None
    return {"checks": checks}


@router.post("/runs/{run_id}/questions/{question_id}/answer")
def answer(
    run_id: str, question_id: str, body: AnswerBody, stores: Stores, owner: Owner
) -> dict[str, Any]:
    """Store the owner's answer and refresh the run's summary; a failed refresh is not an error."""
    if QUESTION_ID.fullmatch(question_id) is None:
        raise ApiError(404, "unknown_question", "That run has no such question.")
    text = body.answer
    try:
        if not isinstance(text, str):
            raise BadAnswerError("the answer is not text")
        checked(text)
    except BadAnswerError as error:
        raise ApiError(422, "invalid_answer", f"{str(error).capitalize()}.") from None
    found = find(stores.records, known_run(stores, run_id), question_id)
    given = record(
        stores.records,
        stores.evidence,
        found.model_copy(update={"version": body.expected_version}),
        text,
        Actor(kind=ActorKind.OWNER, id=owner.subject),
        datetime.now(UTC),
    )
    stores.nudge()
    return {"question": given.question.model_dump(mode="json"), "drops": given.drops}
