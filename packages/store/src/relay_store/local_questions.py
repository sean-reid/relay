"""The questions of a run on local disk, one file each under `runs/<run id>/questions/`."""

from collections.abc import Iterable, Sequence
from pathlib import Path

from relay_domain.questions import Question
from relay_store.errors import DamagedQuestionError
from relay_store.fsio import dump, replace
from relay_store.question_rules import QUESTION_ID, position, position_ids
from relay_store.records import QuestionPage, check_limit, decode_cursor, encode_cursor

DIRECTORY = "questions"
_CURSOR_FIELDS = frozenset({"k"})


def path_of(run_directory: Path, question_id: str) -> Path:
    return run_directory / DIRECTORY / f"{question_id}.json"


def read_one(run_directory: Path, question_id: str) -> Question | None:
    """The question, None when there is none or the id is not one a question can have."""
    if QUESTION_ID.fullmatch(question_id) is None:
        return None
    try:
        return Question.model_validate_json(path_of(run_directory, question_id).read_text("utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError):
        raise DamagedQuestionError(
            f"question {question_id} of run {run_directory.name} is damaged and cannot be read"
        ) from None


def scan(run_directory: Path) -> tuple[tuple[Question, ...], tuple[str, ...]]:
    """The run's questions oldest first, and the ids of the files that do not load."""
    found: list[Question] = []
    damaged: list[str] = []
    for path in sorted((run_directory / DIRECTORY).glob("*.json")):
        try:
            found.append(Question.model_validate_json(path.read_text("utf-8")))
        except (ValueError, OSError):
            damaged.append(path.stem)
    ordered = sorted(found, key=lambda question: (question.asked_at, question.question_id))
    return tuple(ordered), tuple(damaged)


def write(run_directory: Path, question: Question) -> None:
    target = path_of(run_directory, question.question_id)
    target.parent.mkdir(exist_ok=True)
    replace(target, dump(question))


def write_absent(run_directory: Path, questions: Sequence[Question]) -> None:
    for question in questions:
        if not path_of(run_directory, question.question_id).exists():
            write(run_directory, question)


def page(
    pending: Iterable[Question],
    damaged: Sequence[tuple[str, str]],
    limit: int,
    before: str | None,
) -> QuestionPage:
    """The next `limit` of the pending questions after the position `before` names.

    The damaged ones are named on the first page only.
    """
    check_limit(limit)
    ordered = sorted((position(question), question) for question in pending)
    if before is not None:
        after = decode_cursor(before, _CURSOR_FIELDS)["k"]
        position_ids(after)
        ordered = [item for item in ordered if item[0] > after]
    shown = ordered[:limit]
    cursor = encode_cursor({"k": shown[-1][0]}) if len(ordered) > limit else None
    return QuestionPage(
        questions=tuple(question for _, question in shown),
        next=cursor,
        damaged=tuple(damaged) if before is None else (),
    )
