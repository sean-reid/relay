"""Answering one question from the link in a notification, without a login.

Both routes check the token before they read the store. A GET changes nothing, because link
previewers fetch addresses; a POST answers once, and the store's version check makes a second
POST, a replay, or an answer from the dashboard in between a refusal. An option token names one
choice: its GET shows that choice to confirm, or what the question was answered, and its POST
answers with that choice alone.
"""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter
from pydantic import StrictInt

from relay_api.deps import Stores
from relay_api.errors import ApiError
from relay_domain.answer_link import Claims, ExpiredError, LinkError, option_of, verify
from relay_domain.base import Contract
from relay_domain.events import Actor, ActorKind
from relay_domain.questions import Question, defaulting, link_answerable
from relay_store.answering import find, record
from relay_store.errors import UnknownQuestionError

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
    if not link_answerable(question):
        raise ApiError(403, "needs_login", _NEEDS_LOGIN)
    return claims, question


def _option_index(claims: Claims, question: Question) -> int:
    """The position `claims` answers, when its choice is still the one at that position."""
    option = claims.option
    if option is None:
        raise ValueError("a page token names no option")
    at = option.index
    if at >= len(question.choices) or option_of(at, question.choices[at]) != option:
        raise ApiError(409, "question_changed", "The question changed after this link was sent.")
    return at


def _looked_up(stores: Stores, claims: Claims) -> Question:
    found = stores.records.question(claims.run_id, claims.question_id)
    if found is None:
        raise UnknownQuestionError(f"run {claims.run_id} has no question {claims.question_id}")
    return found


def _shown(question: Question) -> dict[str, Any]:
    shown: dict[str, Any] = {
        "task_id": question.task_id,
        "kind": question.kind.value,
        "text": question.text,
        "choices": list(question.choices),
    }
    if defaulting(question):
        stored = question.model_dump(mode="json")
        shown["default"] = {"choice": stored["default_choice"], "at": stored["default_at"]}
    return shown


def _answerer(question: Question) -> str:
    """Who closed an answered question: "owner", "default", or "relay" for anything else."""
    kind = None if question.answered_by is None else question.answered_by.kind
    if kind in (ActorKind.OWNER, ActorKind.LINK):
        return "owner"
    return "default" if kind is ActorKind.DEFAULT else "relay"


def _show_option(stores: Stores, claims: Claims) -> dict[str, Any]:
    question = _looked_up(stores, claims)
    if question.pending and question.version != claims.version:
        raise ApiError(409, "question_changed", "The question changed after this link was sent.")
    if not link_answerable(question):
        raise ApiError(403, "needs_login", _NEEDS_LOGIN)
    index = _option_index(claims, question)
    shown = _shown(question)
    if not question.pending:
        shown["answered"] = {"answer": question.answer, "by": _answerer(question)}
        return {"question": shown}
    return {"question": shown, "option": {"index": index}}


@router.get("/a/{token}")
def show(token: str, stores: Stores) -> dict[str, Any]:
    claims = _claims(stores, token)
    if claims.option is not None:
        return _show_option(stores, claims)
    _, question = _open(stores, token)
    return {"question": _shown(question)}


@router.post("/a/{token}/choose")
def choose(token: str, body: Choice, stores: Stores) -> dict[str, Any]:
    claims, question = _open(stores, token)
    if claims.option is not None and body.choice_index != _option_index(claims, question):
        raise ApiError(422, "invalid_choice", "That is not the choice this link answers.")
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
