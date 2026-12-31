"""Read the questions a run asked its owner, and answer them."""

import getpass
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

import typer

from relay_cli.login_commands import AuthDirOption
from relay_cli.options import RunArgument, StoreOption, require_direct_store
from relay_cli.remote import ApiClient, RemoteError
from relay_cli.remote import resolve as remote_resolve
from relay_cli.remote_commands import ApiUrlOption, client_for, refused
from relay_cli.remote_questions import answered, of_run, pending, remote_held
from relay_domain.commandline import relay_command
from relay_domain.events import Actor, ActorKind, StaleVersionError
from relay_domain.questions import Question, QuestionKind, cancels, drops, typed_answer
from relay_domain.text import shown
from relay_store import held_view
from relay_store.answering import Answered, BadAnswerError, checked, find, record
from relay_store.backend import Backend, open_backend
from relay_store.bundles import Bundles
from relay_store.errors import (
    AlreadyAnsweredError,
    StoreError,
    UnknownQuestionError,
    UnknownRunError,
)
from relay_store.records import LIST_LIMIT_MAX, Records, resolve


class BadInputError(Exception):
    """What the owner typed cannot be answered; nothing was stored."""


class StaleQuestionError(Exception):
    """The API refused an answer because the question moved since it was read."""


Held = Callable[[Question], dict[str, list[str]]]


def held_lines(question: Question, held: Held | None) -> list[str]:
    """The held-out lines of a pending stuck question, laid out under its text."""
    if held is None or not question.pending or question.kind is not QuestionKind.STUCK:
        return []
    lines: list[str] = []
    for check_id, found in held(question).items():
        lines += [f"  held-out check {shown(check_id)}:", *(f"    {shown(line)}" for line in found)]
    return ["", *lines] if lines else []


def block(question: Question, held: Held | None = None) -> str:
    lines = [
        f"question  {question.question_id}",
        f"run       {question.run_id}",
        f"task      {question.task_id}",
        f"kind      {question.kind.value}",
        f"asked     {question.asked_at:%Y-%m-%d %H:%M} UTC by {question.asked_by.value}",
        "",
        *(f"  {line}" for line in shown(question.text).splitlines()),
        *held_lines(question, held),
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


def listing(
    records: Records, run: str | None, bundles: Bundles | None = None
) -> tuple[str, list[tuple[str, str]]]:
    """The text to print, and the (run id, question id) of questions that could not be read."""
    if run is None:
        found, damaged = pending_across_runs(records)
    else:
        run_id = resolve(records, run)
        found = list(records.questions(run_id))
        damaged = [(run_id, question_id) for question_id in records.damaged_questions(run_id)]

    def held(asked: Question) -> dict[str, list[str]]:
        try:
            return held_view.of_question(records, bundles, asked.run_id, asked.question_id)
        except StoreError:
            return {}

    return text_of(found, run, held), damaged


def text_of(found: list[Question], run: str | None, held: Held | None = None) -> str:
    empty = (
        "no question is waiting for an answer" if run is None else f"run {run} asked no question"
    )
    return "\n\n".join(block(question, held) for question in found) or empty


def remote_listing(client: ApiClient, run: str | None) -> tuple[str, list[tuple[str, str]]]:
    if run is None:
        found, damaged = pending(client)
    else:
        found, damaged = of_run(client, remote_resolve(client, run))

    def held(asked: Question) -> dict[str, list[str]]:
        return remote_held(client, asked)

    return text_of(found, run, held), damaged


def chosen_text(question: Question, text: str | None, choice: int | None) -> str:
    if (text is None) == (choice is None):
        raise BadInputError("give the answer as text or with --choice, one of the two")
    if choice is not None:
        if not 1 <= choice <= len(question.choices):
            options = f"1 to {len(question.choices)}" if question.choices else "none"
            raise BadInputError(
                f"question {question.question_id} has no choice {choice}; it has {options}"
            )
        label = question.choices[choice - 1]
        try:
            return checked(label)
        except BadAnswerError as error:
            raise BadInputError(
                f"choice {choice} of question {question.question_id} cannot be sent: {error}"
            ) from None
    assert text is not None
    return checked(typed_answer(text))


def give(
    backend: Backend,
    run: str,
    question_id: str,
    text: str | None,
    choice: int | None,
    actor: Actor,
    at: datetime,
) -> Answered:
    run_id = resolve(backend.records, run)
    found = find(backend.records, run_id, question_id)
    return record(
        backend.records, backend.evidence, found, chosen_text(found, text, choice), actor, at
    )


def stored_as_sent(
    client: ApiClient, run_id: str, question_id: str, sent: str, refusal: RemoteError
) -> Answered:
    """The answer, when a retried request finds the question answered with the text sent."""
    asked, _ = of_run(client, run_id)
    found = next((item for item in asked if item.question_id == question_id), None)
    if found is None or found.answer != sent:
        raise AlreadyAnsweredError(refusal.args[0])
    return Answered(found, drops(found), None)


def give_remote(
    client: ApiClient, run: str, question_id: str, text: str | None, choice: int | None
) -> Answered:
    run_id = remote_resolve(client, run)
    asked, damaged = of_run(client, run_id)
    found = next((item for item in asked if item.question_id == question_id), None)
    if found is None:
        if (run_id, question_id) in damaged:
            raise RemoteError(409, "damaged_question", f"question {question_id} is damaged")
        raise UnknownQuestionError(f"run {run_id} has no question {question_id}")
    if not found.pending:
        raise AlreadyAnsweredError(f"question {question_id} was already answered")
    sent = chosen_text(found, text, choice)
    try:
        stored, dropped = answered(client, run_id, found, sent)
    except RemoteError as error:
        if error.code == "already_answered":
            return stored_as_sent(client, run_id, question_id, sent, error)
        if error.code == "stale_version":
            raise StaleQuestionError(error.args[0]) from None
        raise
    return Answered(stored, dropped, None)


def questions(
    context: typer.Context,
    run: Annotated[
        str | None,
        typer.Argument(help="Run id, or the start of one. Without it, every pending question."),
    ] = None,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """List the questions waiting for an answer, or every question of one run.

    Reads the API when an API URL is set and --store is not, else the file store.
    """
    client = client_for(context, store, api_url, auth_dir)
    if client is None:
        require_direct_store(context, store, "questions")
    try:
        if client is not None:
            with refused():
                text, damaged = remote_listing(client, run)
        else:
            backend = open_backend(store)
            text, damaged = listing(backend.records, run, backend.bundles)
    except (StoreError, OSError, ValueError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    typer.echo(text)
    for run_id, question_id in damaged:
        typer.echo(
            f"question {shown(question_id)} of run {shown(run_id)} is damaged and was left out",
            err=True,
        )


def answer(
    context: typer.Context,
    run: RunArgument,
    question: Annotated[
        str, typer.Argument(help=f"Question id, as {relay_command('questions')} prints it.")
    ],
    text: Annotated[str | None, typer.Argument(help="The answer, 1 to 2000 characters.")] = None,
    choice: Annotated[
        int | None, typer.Option("--choice", help="Number of a listed choice, in place of text.")
    ] = None,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Answer a question.

    With an API URL set and no --store, the answer goes to the API, which wakes the worker.

    Otherwise it is stored in the file store, and the run goes on when you run the controller
    or worker on it again.
    """
    client = client_for(context, store, api_url, auth_dir)
    if client is None:
        require_direct_store(context, store, "answer")
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    try:
        if client is not None:
            with refused():
                given = give_remote(client, run, question, text, choice)
        else:
            backend = open_backend(store)
            given = give(backend, run, question, text, choice, actor, datetime.now(UTC))
    except (BadInputError, BadAnswerError, UnknownRunError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    except AlreadyAnsweredError:
        typer.echo(f"question {question} was already answered; the first answer stands", err=True)
        raise typer.Exit(1) from None
    except (StaleVersionError, StaleQuestionError):
        typer.echo(f"question {question} changed since you read it; list it again", err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    typer.echo(f"answered {given.question.question_id}")
    if cancels(given.question):
        typer.echo("the run will be cancelled when it is next worked")
    elif given.drops:
        typer.echo(f"task {given.question.task_id} will be failed when the run is next worked")
    if given.problem:
        typer.echo(f"the run's summary was not refreshed ({given.problem})", err=True)
