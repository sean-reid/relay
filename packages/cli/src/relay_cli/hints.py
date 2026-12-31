"""Give a running task a hint the owner thought of."""

import getpass
from datetime import UTC, datetime
from typing import Annotated

import typer

from relay_cli.login_commands import AuthDirOption
from relay_cli.options import RunArgument, StoreOption, require_direct_store
from relay_cli.remote import ApiClient
from relay_cli.remote import resolve as remote_resolve
from relay_cli.remote_commands import ApiUrlOption, client_for, refused
from relay_domain.commandline import relay_command
from relay_domain.events import Actor, ActorKind
from relay_domain.hints import MAX_HINT, Hint, HintRefusedError
from relay_domain.text import shown
from relay_store import hinting
from relay_store.backend import open_backend
from relay_store.errors import StoreError
from relay_store.records import resolve


def give_remote(client: ApiClient, run: str, task: str, text: str) -> str:
    """Send the hint and return the id it was stored under."""
    run_id = remote_resolve(client, run)
    reply = client.json("POST", f"/runs/{run_id}/tasks/{task}/hints", body={"text": text})
    return str(Hint.model_validate(reply["hint"]).hint_id)


def hint(
    context: typer.Context,
    run: RunArgument,
    task: Annotated[str, typer.Argument(help=f"Task id, as {relay_command('status')} prints it.")],
    text: Annotated[
        str, typer.Argument(help=f"What to tell the task, up to {MAX_HINT} characters.")
    ],
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Give a task a hint. Its next attempt starts with it; an attempt already running does not
    see it.

    With an API URL set and no --store, the hint goes to the API. Otherwise it is stored in the
    file store.
    """
    client = client_for(context, store, api_url, auth_dir)
    if client is None:
        require_direct_store(context, store, "hint")
    try:
        if client is not None:
            with refused():
                given = give_remote(client, run, task, text)
        else:
            backend = open_backend(store)
            actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
            stored = hinting.give(
                backend.records,
                backend.inputs,
                resolve(backend.records, run),
                task,
                text,
                actor,
                datetime.now(UTC),
            )
            given = stored.hint_id
    except HintRefusedError as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    typer.echo(f"hint {given} given to task {task}; its next attempt starts with it")
