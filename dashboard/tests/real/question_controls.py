"""The question scenarios and the controls that act on them, for the control server."""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from seed import Seeder

from relay_controller import detecting
from relay_controller.channels import notice_of

ANSWER_KEY = "e2e-answer-link-key-0123456789abcdef0123"
DASHBOARD = "http://localhost"


def seed(seeder: Seeder, name: str) -> dict[str, Any]:
    """The runs a questions scenario makes, or nothing for any other scenario."""
    if name == "questions":
        return dict(seeder.questions())
    if name == "questions-combined":
        return dict(seeder.combined_question())
    if name == "questions-many":
        return dict(seeder.many_questions())
    if name == "questions-default":
        return dict(seeder.default_question())
    if name == "questions-inline":
        return dict(seeder.inline_question())
    return {}


def notice_link(seeder: Seeder, run_id: str, question_id: str, option: int | None = None) -> str:
    """The path of the link the controller's notice carries for a pending question of the run,
    or of its link for the choice at `option`."""
    records = seeder.backend.records
    run = records.run(run_id)
    pending = [q for q in records.questions(run_id) if q.pending]
    cutover = datetime(2000, 1, 1, tzinfo=UTC)
    for message in detecting.questions(run, run.project_id, pending, cutover):
        if message.answerable is not None and message.answerable.question_id == question_id:
            notice = notice_of(message, DASHBOARD, ANSWER_KEY.encode())
            link = notice.link if option is None else notice.options[option].url
            assert link is not None
            return urlsplit(link).path
    raise KeyError(question_id)


def route(seeder: Seeder | None, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """Answer a question control, or None when `path` is not one."""
    if path not in ("/answer", "/damage", "/work", "/link"):
        return None
    assert seeder is not None
    if path == "/link":
        option = body.get("option")
        found = notice_link(
            seeder, str(body["run"]), str(body["question"]), None if option is None else int(option)
        )
        return {"path": found}
    if path == "/answer":
        seeder.answer(str(body["run"]), str(body["question"]), str(body["text"]))
        return {}
    if path == "/damage":
        seeder.damage(str(body["run"]), str(body["question"]))
        return {}
    return {"state": seeder.work(str(body["run"]))}
