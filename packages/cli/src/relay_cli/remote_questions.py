"""Questions and publish requests as the control API serves them."""

import json
from typing import Any

from pydantic import ValidationError

from relay_cli.remote import ApiClient, RemoteError, detail, load
from relay_domain.questions import Question
from relay_store.held_view import decoded
from relay_store.records import LIST_LIMIT_MAX

PAGE_SIZE = LIST_LIMIT_MAX
MAX_PAGES = 200
NOT_READABLE = "the API answered with questions this CLI cannot read; update the CLI"


def _read(items: list[Any]) -> list[Question]:
    try:
        return [Question.model_validate(item) for item in items]
    except ValidationError:
        raise RemoteError(200, "bad_reply", NOT_READABLE) from None


def _damaged(page: dict[str, Any]) -> list[tuple[str, str]]:
    return [(item["run_id"], item["question_id"]) for item in page["damaged"]]


def pending(client: ApiClient) -> tuple[list[Question], list[tuple[str, str]]]:
    """Every question waiting for an answer, and the (run id, question id) that could not be read."""
    found: list[Question] = []
    damaged: list[tuple[str, str]] = []
    before = None
    seen: set[str] = set()
    for _ in range(MAX_PAGES):
        params: dict[str, Any] = {"limit": PAGE_SIZE}
        if before:
            params["before"] = before
        try:
            page = client.json("GET", "/questions", params=params)
            found += _read([item["question"] for item in page["items"]])
            damaged += _damaged(page)
            before = page["next"]
        except (KeyError, TypeError):
            raise RemoteError(200, "bad_reply", NOT_READABLE) from None
        if before is None:
            return found, damaged
        if not isinstance(before, str) or not before or before in seen:
            raise RemoteError(200, "bad_reply", "the API's question cursor does not advance")
        seen.add(before)
    raise RemoteError(
        200, "too_many_pages", f"the API listed more than {MAX_PAGES} pages of questions; stopped"
    )


def of_run(client: ApiClient, run_id: str) -> tuple[list[Question], list[tuple[str, str]]]:
    """Every question of the run, answered ones too, and those that could not be read."""
    try:
        page = client.json("GET", f"/runs/{run_id}/questions")
        return _read(list(page["items"])), _damaged(page)
    except (KeyError, TypeError):
        raise RemoteError(200, "bad_reply", NOT_READABLE) from None


def answered(
    client: ApiClient, run_id: str, question: Question, text: str
) -> tuple[Question, bool]:
    """Send the answer to `question` as read, and return the stored question and whether it drops."""
    body = {"answer": text, "expected_version": question.version}
    path = f"/runs/{run_id}/questions/{question.question_id}/answer"
    try:
        reply = client.json("POST", path, body=body)
        return _read([reply["question"]])[0], bool(reply["drops"])
    except (KeyError, TypeError):
        raise RemoteError(200, "bad_reply", NOT_READABLE) from None


def request_publish(client: ApiClient, reference: str) -> str:
    """Ask the API to publish the run, as the dashboard does, and say what was recorded."""
    run = detail(client, reference)["run"]
    run_id, state = run["run_id"], run["state"]
    if state != "publishing":
        raise RemoteError(
            409, "not_publishing", f"run {run_id} is {state}, not publishing; nothing to publish"
        )
    reply = client.call(
        "POST", f"/runs/{run_id}/publish", body={"expected_version": run["version"]}
    )
    load(reply)
    lead = "publish requested" if reply.status == 202 else "publish was already requested"
    return f"{lead} for run {run_id}\nthe request is recorded; the worker machine publishes it"


def remote_held(client: ApiClient, question: Question) -> dict[str, list[str]]:
    """The held-out lines the API keeps for a question, or none when it has none to give."""
    path = f"/runs/{question.run_id}/questions/{question.question_id}/held-out"
    try:
        return decoded(json.dumps(client.json("GET", path)["checks"]).encode())
    except (RemoteError, KeyError, TypeError):
        return {}
