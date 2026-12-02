"""The question scenarios and the controls that act on them, for the control server."""

from typing import Any

from seed import Seeder


def seed(seeder: Seeder, name: str) -> dict[str, Any]:
    """The runs a questions scenario makes, or nothing for any other scenario."""
    if name == "questions":
        return dict(seeder.questions())
    if name == "questions-many":
        return dict(seeder.many_questions())
    if name == "questions-inline":
        return dict(seeder.inline_question())
    return {}


def route(seeder: Seeder | None, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
    """Answer a question control, or None when `path` is not one."""
    if path not in ("/answer", "/damage", "/work"):
        return None
    assert seeder is not None
    if path == "/answer":
        seeder.answer(str(body["run"]), str(body["question"]), str(body["text"]))
        return {}
    if path == "/damage":
        seeder.damage(str(body["run"]), str(body["question"]))
        return {}
    return {"state": seeder.work(str(body["run"]))}
