"""The questions of a run on local disk, one file each under `runs/<run id>/questions/`."""

from collections.abc import Iterable, Sequence
from pathlib import Path

from relay_domain.questions import Question
from relay_store.fsio import dump, replace
from relay_store.question_rules import position, position_ids
from relay_store.records import QuestionPage, check_limit, decode_cursor, encode_cursor

DIRECTORY = "questions"
_CURSOR_FIELDS = frozenset({"k"})


def path_of(run_directory: Path, question_id: str) -> Path:
    return run_directory / DIRECTORY / f"{question_id}.json"


def read_one(run_directory: Path, question_id: str) -> Question | None:
    try:
        return Question.model_validate_json(path_of(run_directory, question_id).read_text("utf-8"))
    except FileNotFoundError:
        return None


def read_all(run_directory: Path) -> tuple[Question, ...]:
    found = (
        Question.model_validate_json(path.read_text("utf-8"))
        for path in (run_directory / DIRECTORY).glob("*.json")
    )
    return tuple(sorted(found, key=lambda question: (question.asked_at, question.question_id)))


def write(run_directory: Path, question: Question) -> None:
    target = path_of(run_directory, question.question_id)
    target.parent.mkdir(exist_ok=True)
    replace(target, dump(question))


def write_absent(run_directory: Path, questions: Sequence[Question]) -> None:
    for question in questions:
        if not path_of(run_directory, question.question_id).exists():
            write(run_directory, question)


def page(pending: Iterable[Question], limit: int, before: str | None) -> QuestionPage:
    """The next `limit` of the pending questions after the position `before` names."""
    check_limit(limit)
    ordered = sorted((position(question), question) for question in pending)
    if before is not None:
        after = decode_cursor(before, _CURSOR_FIELDS)["k"]
        position_ids(after)
        ordered = [item for item in ordered if item[0] > after]
    shown = ordered[:limit]
    cursor = encode_cursor({"k": shown[-1][0]}) if len(ordered) > limit else None
    return QuestionPage(questions=tuple(question for _, question in shown), next=cursor)
