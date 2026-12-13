"""Answering one question from the link in a notification, without a login.

Both routes check the token before they read the store. A GET changes nothing, because link
previewers fetch addresses; a POST answers once, and the store's version check makes a second
POST, a replay, or an answer from the dashboard in between a refusal.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from pydantic import StrictInt

from relay_api.deps import Stores
from relay_api.errors import ApiError
from relay_domain.answer_link import Claims, ExpiredError, LinkError, verify
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import Question, QuestionKind
from relay_store.answering import find, record

router = APIRouter()
ACTOR = Actor(kind=ActorKind.LINK, id="notification link")
_NEEDS_LOGIN = "That question needs you signed in to the dashboard."


class Choice(Contract):
    choice_index: StrictInt


def _now() -> datetime:
    return datetime.now(UTC)


def _unknown() -> ApiError:
    return ApiError(404, "unknown_link", "This link does not open anything.")


def _claims(stores: Stores, token: str) -> Claims:
    key = stores.answer_key()
    if key is None:
        raise _unknown()
    try:
        return verify(key.encode(), token, _now())
    except ExpiredError:
        raise ApiError(410, "link_expired", "This link has expired.") from None
    except (LinkError, ValueError):
        raise _unknown() from None


def _open(stores: Stores, token: str) -> tuple[Claims, Question]:
    """The claims of `token` and the question they name, when a link may still answer it."""
    claims = _claims(stores, token)
    run = stores.records.run(claims.run_id)
    question = find(stores.records, run.run_id, claims.question_id)
    if question.version != claims.version:
        raise ApiError(409, "question_changed", "The question changed after this link was sent.")
    if question.kind is QuestionKind.BUDGET or not question.choices:
        raise ApiError(403, "needs_login", _NEEDS_LOGIN)
    return claims, question


@router.get("/a/{token}")
def show(token: str, stores: Stores) -> dict[str, Any]:
    claims, question = _open(stores, token)
    return {
        "question": {
            "run_id": question.run_id,
            "question_id": question.question_id,
            "task_id": question.task_id,
            "kind": question.kind.value,
            "text": question.text,
            "choices": list(question.choices),
            "asked_at": question.asked_at.isoformat().replace("+00:00", "Z"),
        },
        "expires_at": claims.expires_at.isoformat().replace("+00:00", "Z"),
    }


@router.post("/a/{token}/choose")
def choose(token: str, body: Choice, stores: Stores) -> dict[str, Any]:
    _, question = _open(stores, token)
    if not 0 <= body.choice_index < len(question.choices):
        raise ApiError(422, "invalid_choice", "That is not one of the choices.")
    given = record(
        stores.records,
        stores.evidence,
        question,
        question.choices[body.choice_index],
        ACTOR,
        _now(),
    )
    stores.nudge()
    return {"answer": question.choices[body.choice_index], "drops": given.drops}
