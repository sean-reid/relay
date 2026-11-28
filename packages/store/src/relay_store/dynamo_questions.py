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
from relay_store.errors import InvalidCursorError, StoreError, StoreUnavailableError
from relay_store.question_rules import PENDING_PARTITION, answered, position, position_ids
from relay_store.records import QuestionPage

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

PREFIX = "QUESTION#"
HELD = "#version = :version AND #state = :state"
BATCH_LIMIT = 99


def sort_key(question: Question) -> str:
    return f"{PREFIX}{question.question_id}"


def get(db: "DynamoRecords", run_id: str, question_id: str, deadline: float) -> Question | None:
    item = db._get(run_pk(run_id), f"{PREFIX}{question_id}", deadline)
    return None if item is None else Question.model_validate_json(item["record"]["S"])


def listing(db: "DynamoRecords", run_id: str) -> tuple[Question, ...]:
    found = db._query(run_id, PREFIX, db._deadline())
    held = (Question.model_validate_json(item["record"]["S"]) for item in found)
    return tuple(sorted(held, key=lambda question: (question.asked_at, question.question_id)))


def ask(db: "DynamoRecords", questions: Sequence[Question]) -> None:
    """Write the questions not stored yet in one transaction, retried if another writer won."""
    if not questions:
        return
    run_id = questions[0].run_id
    if any(question.run_id != run_id for question in questions):
        raise ValueError("one call asks the questions of one run")
    unique = list({question.question_id: question for question in questions}.values())
    if len(unique) > BATCH_LIMIT:
        raise StoreError(f"a call asks at most {BATCH_LIMIT} questions")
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
    found = tuple(Question.model_validate_json(item["record"]["S"]) for item in items)
    return QuestionPage(questions=found, next=cursor)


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
