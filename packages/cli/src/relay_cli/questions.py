"""Read the questions a run asked its owner, and answer them."""

import getpass
import unicodedata
from datetime import UTC, datetime
from typing import Annotated

import typer

from relay_cli.options import RunArgument, StoreOption, require_direct_store
from relay_domain.events import Actor, ActorKind, StaleVersionError
from relay_domain.questions import MAX_ANSWER, Question, drops
from relay_store.backend import open_backend
from relay_store.errors import AlreadyAnsweredError, StoreError, UnknownRunError
from relay_store.records import LIST_LIMIT_MAX, Records, resolve
from relay_store.summary import refresh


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
        when = f"{question.answered_at:%Y-%m-%d %H:%M} UTC" if question.answered_at else ""
        lines += ["", f"answered {when} by {shown(question.answered_by.id)}", ""]
        lines += [f"  {line}" for line in shown(question.answer).splitlines()]
    return "\n".join(lines)


def pending_across_runs(records: Records) -> tuple[list[Question], list[tuple[str, str]]]:
    found: list[Question] = []
    damaged: list[tuple[str, str]] = []
    before = None
    while True:
        page = records.pending_questions(LIST_LIMIT_MAX, before)
        found.extend(page.questions)
        damaged.extend(page.damaged)
        if page.next is None:
            return found, damaged
        before = page.next


def listing(records: Records, run: str | None) -> tuple[str, list[tuple[str, str]]]:
    """The text to print, and the (run id, question id) of questions that could not be read."""
    if run is None:
        found, damaged = pending_across_runs(records)
        empty = "no question is waiting for an answer"
    else:
        run_id = resolve(records, run)
        found = list(records.questions(run_id))
        damaged = [(run_id, question_id) for question_id in records.damaged_questions(run_id)]
        empty = f"run {run} asked no question"
    return "\n\n".join(block(question) for question in found) or empty, damaged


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
        if question_id in records.damaged_questions(run_id):
            raise StoreError(
                f"question {question_id} of run {run_id} is damaged and cannot be read"
            )
        raise BadInputError(f"run {run_id} has no question {question_id}")
    if not found.pending:
        raise AlreadyAnsweredError(f"question {question_id} was already answered")
    return records.answer_question(found, chosen_text(found, text, choice), actor, at)


def questions(
    context: typer.Context,
    run: Annotated[
        str | None,
        typer.Argument(help="Run id, or the start of one. Without it, every pending question."),
    ] = None,
    store: StoreOption = None,
) -> None:
    """List the questions waiting for an answer, or every question of one run."""
    require_direct_store(context, store, "questions")
    try:
        text, damaged = listing(open_backend(store).records, run)
    except (StoreError, OSError, ValueError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    typer.echo(text)
    for run_id, question_id in damaged:
        typer.echo(f"question {question_id} of run {run_id} is damaged and was left out", err=True)


def answer(
    context: typer.Context,
    run: RunArgument,
    question: Annotated[str, typer.Argument(help="Question id, as agentctl questions prints it.")],
    text: Annotated[str | None, typer.Argument(help="The answer, 1 to 2000 characters.")] = None,
    choice: Annotated[
        int | None, typer.Option("--choice", help="Number of a listed choice, in place of text.")
    ] = None,
    store: StoreOption = None,
) -> None:
    """Answer a question. The run goes on when you run the controller or worker on it again."""
    require_direct_store(context, store, "answer")
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    try:
        backend = open_backend(store)
        done = give(backend.records, run, question, text, choice, actor, datetime.now(UTC))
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
    if drops(done):
        typer.echo(f"task {done.task_id} will be failed when the run is next worked")
    problem = refresh(backend.records, backend.evidence, done.run_id)
    if problem:
        typer.echo(f"the run's summary was not refreshed ({problem})", err=True)
