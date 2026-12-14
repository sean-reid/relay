"""Answering a question with its default once the owner has not replied in time."""

from collections.abc import Callable, Sequence
from datetime import datetime

from relay_domain.events import Actor, ActorKind, StaleVersionError
from relay_domain.questions import Question, default_due
from relay_store.answering import record
from relay_store.errors import AlreadyAnsweredError, DamagedQuestionError, UnknownQuestionError
from relay_store.evidence import EvidenceStore
from relay_store.records import Records

DEFAULTED = Actor(kind=ActorKind.DEFAULT, id="default")
_LOST = (AlreadyAnsweredError, StaleVersionError, DamagedQuestionError, UnknownQuestionError)


def take_defaults(
    records: Records,
    evidence: EvidenceStore,
    waiting: Sequence[Question],
    clock: Callable[[], datetime],
) -> list[Question]:
    """Answer each of `waiting` whose default is due, and return the ones this call answered.

    The store takes one answer per question at the version read, so an owner's answer that lands
    first is kept and the default is dropped."""
    answered = []
    for question in waiting:
        if question.default_choice is None or not default_due(question, clock()):
            continue
        try:
            answered.append(
                record(
                    records, evidence, question, question.default_choice, DEFAULTED, clock()
                ).question
            )
        except _LOST:
            continue
    return answered
