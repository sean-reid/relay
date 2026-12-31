"""Read and change the notes kept for one repository.

Through the API when one is configured and no store was named, else on the file store.
"""

import getpass
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Annotated

import typer
from pydantic import TypeAdapter, ValidationError

from relay_cli.login_commands import AuthDirOption
from relay_cli.options import StoreOption
from relay_cli.remote import ApiClient, RemoteError
from relay_cli.remote_commands import ApiUrlOption, client_for, refused
from relay_domain import notes as rules
from relay_domain.commandline import relay_command
from relay_domain.events import Actor, ActorKind
from relay_domain.identifiers import Repository
from relay_domain.notes import Note, NoteKind, NoteOrigin, NoteStatus, OriginKind, RepoNotes
from relay_store.backend import file_backend
from relay_store.errors import StoreError
from relay_store.local import default_root
from relay_store.notes import NoteRecords

_REPOSITORY = TypeAdapter(Repository)
RECORD_FIELDS = ("schema_version", "repository", "version", "notes")
ACTIONS = ("list", "add", "edit", "accept", "drop")
REFUSED_STATUSES = (404, 409, 422)
READ_SECONDS = 10
PAST = {"edit": "edited", "accept": "accepted", "drop": "dropped"}
USAGE = {
    "add": f"{relay_command('notes')} REPO add TEXT [--narrow]",
    "edit": f"{relay_command('notes')} REPO edit ID TEXT",
    "accept": f"{relay_command('notes')} REPO accept ID",
    "drop": f"{relay_command('notes')} REPO drop ID",
}


def _line(note: Note) -> str:
    where = note.origin.kind.value + (f" {note.origin.run_id}" if note.origin.run_id else "")
    return f"{note.id}  {note.status.value:<8}  {note.kind.value:<6}  {where:<10}  {note.text}"


def _show(held: RepoNotes, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps(held.model_dump(mode="json"), indent=2, sort_keys=True))
        return
    live = rules.active(held)
    shown = [note for note in held.notes if note.status is not NoteStatus.DROPPED]
    typer.echo(
        f"{held.repository}: {len(shown)} notes, {len(live)} active "
        f"(limit {rules.MAX_ACTIVE}), {len(rules.brief_text(live))} of "
        f"{rules.MAX_BRIEF_CHARS} brief characters"
    )
    for note in shown:
        typer.echo(_line(note))
    proposed = rules.waiting(held)
    if proposed:
        typer.echo(f"{proposed} proposed; none reaches a brief until accepted")


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(1)


def _usage(action: str) -> typer.Exit:
    typer.echo(f"usage: {USAGE[action]}", err=True)
    return typer.Exit(2)


def parsed(data: object) -> RepoNotes:
    if not isinstance(data, dict):
        raise RemoteError(200, "bad_reply", "the API answered with something other than a record")
    try:
        return RepoNotes.model_validate({key: data[key] for key in RECORD_FIELDS})
    except (KeyError, ValidationError):
        raise RemoteError(
            200, "bad_reply", "the API answered with a record that is not notes"
        ) from None


def _remote(
    client: ApiClient, repository: str, action: str, note_id: str, text: str, narrow: bool
) -> RepoNotes:
    path = f"/repos/{repository}/notes"
    kind = NoteKind.NARROW if narrow else NoteKind.INFORM
    if action == "list":
        return parsed(client.json("GET", path, tries=1, timeout=READ_SECONDS))
    if action == "add":
        return parsed(client.json("POST", path, body={"text": text, "kind": kind.value}))
    if action == "edit":
        return parsed(client.json("PUT", f"{path}/{note_id}", body={"text": text}))
    if action == "accept":
        return parsed(client.json("POST", f"{path}/{note_id}/accept"))
    return parsed(client.json("DELETE", f"{path}/{note_id}"))


def _local(
    notes: NoteRecords, repository: str, action: str, note_id: str, text: str, narrow: bool
) -> RepoNotes:
    if action == "list":
        return notes.read(repository)
    now = datetime.now(UTC)
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    note_id_new = rules.new_id()
    edits: dict[str, Callable[[RepoNotes], tuple[RepoNotes, Note]]] = {
        "add": lambda held: rules.add(
            held,
            text,
            NoteKind.NARROW if narrow else NoteKind.INFORM,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            now,
            actor,
            note_id_new,
        ),
        "edit": lambda held: rules.edit(held, note_id, text, now),
        "accept": lambda held: rules.accept(held, note_id, actor, now),
        "drop": lambda held: rules.drop(held, note_id),
    }
    return notes.change(repository, edits[action])[0]


def notes(
    context: typer.Context,
    repository: Annotated[str, typer.Argument(help="OWNER/NAME of the repository.")],
    action: Annotated[
        str, typer.Argument(help="list (the default), add, edit, accept, or drop.")
    ] = "list",
    words: Annotated[
        list[str] | None, typer.Argument(help="add: the text. edit: the note id, then the text.")
    ] = None,
    narrow: Annotated[
        bool, typer.Option("--narrow", help="add: the text is one more protected path.")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="list: print the record as JSON.")
    ] = False,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """List the notes kept for a repository, or add, edit, accept, or drop one.

    A note informs a later brief, or with --narrow names one more protected path. A proposed
    note reaches no brief until it is accepted. Active notes are capped at 50 and 2000 characters
    of brief text.
    """
    if action not in ACTIONS:
        typer.echo(f"unknown action {action!r}; use one of {', '.join(ACTIONS)}", err=True)
        raise typer.Exit(2)
    given = words or []
    if action in ("accept", "drop") and len(given) != 1:
        raise _usage(action)
    if action == "edit" and len(given) < 2:
        raise _usage(action)
    if action == "add" and not given:
        raise _usage(action)
    if action == "list" and given:
        typer.echo(f"list takes no more arguments; got {' '.join(given)!r}", err=True)
        raise typer.Exit(2)
    if (narrow and action != "add") or (as_json and action != "list"):
        typer.echo("--narrow goes with add, and --json with list", err=True)
        raise typer.Exit(2)
    try:
        _REPOSITORY.validate_python(repository)
    except ValidationError:
        typer.echo(f"{repository} is not OWNER/NAME", err=True)
        raise typer.Exit(2) from None
    if action == "edit":
        note_id, text = given[0], " ".join(given[1:])
    elif action in ("accept", "drop"):
        note_id, text = given[0], ""
    else:
        note_id, text = "", " ".join(given)
    client = client_for(context, store, api_url, auth_dir)
    try:
        if client is None:
            held = _local(
                file_backend(store or default_root()).notes,
                repository,
                action,
                note_id,
                text,
                narrow,
            )
        else:
            with refused():
                try:
                    held = _remote(client, repository, action, note_id, text, narrow)
                except RemoteError as error:
                    if error.status in REFUSED_STATUSES:
                        raise _fail(str(error)) from None
                    raise
    except rules.NoteRefusedError as error:
        raise _fail(str(error)) from None
    except (StoreError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    if action == "list":
        _show(held, as_json)
        return
    _show_change(action, held, note_id)


def _show_change(action: str, held: RepoNotes, note_id: str) -> None:
    if action == "add":
        typer.echo(f"added {held.notes[-1].id}")
    else:
        typer.echo(f"{PAST[action]} {note_id}")
    _show(held, False)
