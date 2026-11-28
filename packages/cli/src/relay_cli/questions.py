"""Read the questions a run asked its owner, and answer them."""

import getpass
import unicodedata
from datetime import UTC, datetime
from typing import Annotated

import typer

from relay_cli.options import RunArgument, StoreOption
from relay_domain.events import Actor, ActorKind, StaleVersionError
from relay_domain.questions import MAX_ANSWER, Question
from relay_store.backend import open_backend
from relay_store.errors import AlreadyAnsweredError, StoreError, UnknownRunError
from relay_store.records import LIST_LIMIT_MAX, Records, resolve


class BadInputError(Exception):
    """What the owner typed cannot be answered; nothing was stored."""


def shown(text: str) -> str:
    """Text with the control characters a terminal would act on taken out."""
    return "".join(
        char for char in text if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf")
    )


def block(question: Question) -> str:
    lines = [
        f"question  {question.question_id}",
        f"run       {question.run_id}",
        f"task      {question.task_id}",
        f"kind      {question.kind.value}",
        f"asked     {question.asked_at:%Y-%m-%d %H:%M} UTC by {question.asked_by.value}",
        "",
        *(f"  {line}" for line in shown(question.text).splitlines()),
    ]
    if question.choices:
        lines += ["", "choices"]
        lines += [f"  {number}  {shown(item)}" for number, item in enumerate(question.choices, 1)]
    if question.answer is not None and question.answered_by is not None:
        lines += ["", f"answered by {shown(question.answered_by.id)}", ""]
        lines += [f"  {line}" for line in shown(question.answer).splitlines()]
    return "\n".join(lines)


def pending_across_runs(records: Records) -> list[Question]:
    found: list[Question] = []
    before = None
    while True:
        page = records.pending_questions(LIST_LIMIT_MAX, before)
        found.extend(page.questions)
        if page.next is None:
            return found
        before = page.next


def listing(records: Records, run: str | None) -> str:
    if run is None:
        found = pending_across_runs(records)
        empty = "no question is waiting for an answer"
    else:
        found = list(records.questions(resolve(records, run)))
        empty = f"run {run} asked no question"
    return "\n\n".join(block(question) for question in found) or empty


def chosen_text(question: Question, text: str | None, choice: int | None) -> str:
    if (text is None) == (choice is None):
        raise BadInputError("give the answer as text or with --choice, one of the two")
    if choice is not None:
        if not 1 <= choice <= len(question.choices):
            options = f"1 to {len(question.choices)}" if question.choices else "none"
            raise BadInputError(
                f"question {question.question_id} has no choice {choice}; it has {options}"
            )
        return question.choices[choice - 1]
    assert text is not None
    if not text.strip():
        raise BadInputError("the answer is empty")
    if len(text) > MAX_ANSWER:
        raise BadInputError(f"the answer is {len(text)} characters; the limit is {MAX_ANSWER}")
    return text


def give(
    records: Records,
    run: str,
    question_id: str,
    text: str | None,
    choice: int | None,
    actor: Actor,
    at: datetime,
) -> Question:
    run_id = resolve(records, run)
    found = next((q for q in records.questions(run_id) if q.question_id == question_id), None)
    if found is None:
        raise BadInputError(f"run {run_id} has no question {question_id}")
    answer = chosen_text(found, text, choice)
    return records.answer_question(found, answer, actor, at)


def questions(
    run: Annotated[
        str | None,
        typer.Argument(help="Run id, or the start of one. Without it, every pending question."),
    ] = None,
    store: StoreOption = None,
) -> None:
    """List the questions waiting for an answer, or every question of one run."""
    try:
        typer.echo(listing(open_backend(store).records, run))
    except (StoreError, OSError, ValueError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None


def answer(
    run: RunArgument,
    question: Annotated[str, typer.Argument(help="Question id, as agentctl questions prints it.")],
    text: Annotated[str | None, typer.Argument(help="The answer, 1 to 2000 characters.")] = None,
    choice: Annotated[
        int | None, typer.Option("--choice", help="Number of a listed choice, in place of text.")
    ] = None,
    store: StoreOption = None,
) -> None:
    """Answer a question. The run goes on when you run the controller or worker on it again."""
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    try:
        done = give(
            open_backend(store).records, run, question, text, choice, actor, datetime.now(UTC)
        )
    except (BadInputError, UnknownRunError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    except AlreadyAnsweredError:
        typer.echo(f"question {question} was already answered; the first answer stands", err=True)
        raise typer.Exit(1) from None
    except StaleVersionError:
        typer.echo(f"question {question} changed since you read it; list it again", err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    typer.echo(f"answered {done.question_id}")
