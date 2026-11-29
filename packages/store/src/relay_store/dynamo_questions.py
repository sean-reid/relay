"""The questions of a run in the DynamoDB table, items `QUESTION#<id>` beside the RUN item.

A pending question also holds `gsi1pk` `QUESTIONS` and `gsi1sk` of its listing position, which
places it in the index `gsi1` oldest first. Answering writes the item again without them.
The index projects `record` and its keys, which is all a page reads.
"""

import time
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from relay_domain.events import Actor
from relay_domain.questions import Question
from relay_store.dynamo_io import NOT_THERE, UNKNOWN, pause
from relay_store.dynamo_items import Item, n, run_pk, s
from relay_store.dynamo_listing import index_page
from relay_store.errors import (
    DamagedQuestionError,
    InvalidCursorError,
    StoreUnavailableError,
)
from relay_store.question_rules import (
    PENDING_PARTITION,
    QUESTION_ID,
    answered,
    one_run,
    position,
    position_ids,
)
from relay_store.records import QuestionPage

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

PREFIX = "QUESTION#"
HELD = "#version = :version AND #state = :state"


def sort_key(question: Question) -> str:
    return f"{PREFIX}{question.question_id}"


def _load(item: Item) -> Question | None:
    try:
        return Question.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError):
        return None


def get(db: "DynamoRecords", run_id: str, question_id: str, deadline: float) -> Question | None:
    """The question, None when there is none or the id is not one a question can have."""
    if QUESTION_ID.fullmatch(question_id) is None:
        return None
    item = db._get(run_pk(run_id), f"{PREFIX}{question_id}", deadline)
    if item is None:
        return None
    found = _load(item)
    if found is None:
        raise DamagedQuestionError(
            f"question {question_id} of run {run_id} is damaged and cannot be read"
        )
    return found


def scan(db: "DynamoRecords", run_id: str) -> tuple[tuple[Question, ...], tuple[str, ...]]:
    """The run's questions oldest first, and the ids of the items that do not load."""
    valid: list[Question] = []
    damaged: list[str] = []
    for item in db._query(run_id, PREFIX, db._deadline()):
        found = _load(item)
        if found is None:
            damaged.append(item["sk"]["S"].removeprefix(PREFIX))
        else:
            valid.append(found)
    ordered = sorted(valid, key=lambda question: (question.asked_at, question.question_id))
    return tuple(ordered), tuple(damaged)


def listing(db: "DynamoRecords", run_id: str) -> tuple[Question, ...]:
    return scan(db, run_id)[0]


def ask(db: "DynamoRecords", questions: Sequence[Question]) -> None:
    """Write the questions not stored yet in one transaction, retried if another writer won."""
    if not questions:
        return
    run_id = one_run(questions)
    unique = list({question.question_id: question for question in questions}.values())
    deadline = db._deadline()
    token = uuid4().hex
    turn = 0
    while True:
        stored = {question.question_id for question in listing(db, run_id)}
        fresh = [question for question in unique if question.question_id not in stored]
        if not fresh:
            return
        writes = [
            db._run_exists(run_id),
            *(db._put(_item(question, token), NOT_THERE) for question in fresh),
        ]
        failed = db._transact(writes, deadline)
        if not failed:
            return
        if db._token(run_pk(run_id), sort_key(fresh[0]), deadline) == token:
            return
        if time.monotonic() >= deadline:
            raise StoreUnavailableError(
                f"the questions of {run_id} were not confirmed; they may have been written"
            )
        pause(turn)
        turn += 1


def answer(db: "DynamoRecords", seen: Question, text: str, actor: Actor, at: datetime) -> Question:
    """The write holds only while the stored item is at the version the caller read, pending."""
    deadline = db._deadline()
    token = uuid4().hex
    turn = 0
    while True:
        held = get(db, seen.run_id, seen.question_id, deadline)
        moved = answered(held, seen, text, actor, at)
        values = {":version": n(seen.version), ":state": s("pending")}
        write = db._put(_item(moved, token), HELD, values)
        failed = db._transact([write], deadline)
        if not failed:
            return moved
        if db._token(run_pk(seen.run_id), sort_key(seen), deadline) == token:
            return moved
        if UNKNOWN in failed and time.monotonic() >= deadline:
            raise StoreUnavailableError(
                f"the answer to {seen.question_id} was not confirmed; it may have been written"
            )
        pause(turn)
        turn += 1


def pending(db: "DynamoRecords", limit: int, before: str | None) -> QuestionPage:
    items, cursor = index_page(db, PENDING_PARTITION, True, limit, before, _require_position)
    found: list[Question] = []
    damaged: list[tuple[str, str]] = []
    for item in items:
        question = _load(item)
        if question is None:
            damaged.append(
                (item["pk"]["S"].removeprefix("RUN#"), item["sk"]["S"].removeprefix(PREFIX))
            )
        else:
            found.append(question)
    return QuestionPage(questions=tuple(found), next=cursor, damaged=tuple(damaged))


def _item(question: Question, token: str) -> Item:
    item: Item = {
        "pk": s(run_pk(question.run_id)),
        "sk": s(sort_key(question)),
        "record": s(question.model_dump_json()),
        "version": n(question.version),
        "state": s(question.state.value),
        "token": s(token),
    }
    if question.pending:
        item["gsi1pk"] = s(PENDING_PARTITION)
        item["gsi1sk"] = s(position(question))
    return item


def _require_position(found: dict[str, str]) -> None:
    run_id, question_id = position_ids(found["gsi1sk"])
    valid = (
        found["gsi1pk"] == PENDING_PARTITION
        and found["pk"] == run_pk(run_id)
        and found["sk"] == f"{PREFIX}{question_id}"
    )
    if not valid:
        raise InvalidCursorError("the cursor is not one this store gave out")
