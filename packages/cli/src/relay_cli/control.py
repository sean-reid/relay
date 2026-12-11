"""Ask for a run to be paused, resumed, or cancelled, or for the whole store to be paused.

These record a request. The CLI never moves a run; the controller applies the request later.
"""

import getpass
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, NamedTuple, NoReturn

import typer

from relay_cli.auth import AuthError, LoginRequiredError
from relay_cli.login_commands import AuthDirOption
from relay_cli.options import RunArgument, StoreOption
from relay_cli.remote import ApiClient, RemoteError, load
from relay_cli.remote import resolve as remote_resolve
from relay_cli.remote_commands import ApiUrlOption, client_for, refused
from relay_domain.control import RunControl, Wanted, pending
from relay_domain.events import Actor, ActorKind
from relay_domain.loading import explain
from relay_store.backend import Backend, file_backend
from relay_store.errors import (
    CancellingError,
    ControlTimeError,
    DamagedControlError,
    NotLiveError,
    NotPausedError,
    StoreError,
    UncancellableError,
)
from relay_store.local import default_root
from relay_store.records import resolve
from relay_store.report import OWNER_ZONE

VERBS = {Wanted.PAUSED: "pause", Wanted.RUNNING: "resume", Wanted.CANCELLED: "cancel"}
STAYS = {
    Wanted.PAUSED: "until then the run goes on",
    Wanted.RUNNING: "until then the run stays as it is",
    Wanted.CANCELLED: "until then the run goes on",
}
REFUSALS = {
    "run_finished": "the run has ended; nothing can be asked of it",
    "cancelling": "a cancel is already asked for this run, so it cannot be paused or resumed",
    "not_paused": "the run is not paused and has no pause waiting, so there is nothing to resume",
    "clock": "the store's last pause or resume is dated after now; a clock is out of step",
    "damaged_control": "the stored control cannot be read; nothing was changed",
    "damaged_records": (
        "a task or attempt record of the run cannot be read, and cancelling reads them; "
        "nothing was changed, and the run goes on. Repair the record or wait for a newer "
        "release of the machine, then cancel again"
    ),
}
LOCAL_REFUSALS: dict[type[StoreError], str] = {
    NotLiveError: "run_finished",
    CancellingError: "cancelling",
    NotPausedError: "not_paused",
    ControlTimeError: "clock",
    DamagedControlError: "damaged_control",
    UncancellableError: "damaged_records",
}
MONTH_HOLD = ("controller", "month-limit")
AGAIN = "the loop holds again while the month's limit is reached"
DAMAGED = "stored in a form that cannot be read"
READ_SECONDS = 5
ALL = typer.Option("--all", help="Every run in the store, not one run.")


class Asked(NamedTuple):
    view: dict[str, Any]
    changed: bool


def interactive() -> bool:
    return sys.stdin.isatty()


def when(stamp: str) -> str:
    return datetime.fromisoformat(stamp).astimezone(OWNER_ZONE).strftime("%Y-%m-%d %H:%M %Z")


def month_held(held: dict[str, Any]) -> bool:
    by = held.get("changed_by")
    return (
        held.get("paused") is True
        and isinstance(by, dict)
        and (by.get("kind"), by.get("id")) == MONTH_HOLD
    )


def _store_record(client: ApiClient | None, backend: Backend | None) -> dict[str, Any]:
    if client is not None:
        return _read(client, "/control")
    assert backend is not None
    return backend.control.store_control().model_dump(mode="json")


def run_view(backend: Backend, control: RunControl) -> dict[str, Any]:
    state = backend.records.run(control.run_id).state
    return {**control.model_dump(mode="json"), "pending": pending(control, state)}


def _refuse(code: str) -> NoReturn:
    typer.echo(REFUSALS[code], err=True)
    raise typer.Exit(1)


def _attempt(client: ApiClient | None, action: Callable[[], Asked]) -> Asked:
    try:
        if client is None:
            return action()
        with refused():
            try:
                return action()
            except RemoteError as error:
                if error.code in REFUSALS:
                    _refuse(error.code)
                raise
    except tuple(LOCAL_REFUSALS) as error:
        _refuse(LOCAL_REFUSALS[type(error)])
    except ValueError as error:
        typer.echo(explain(error), err=True)
        raise typer.Exit(2) from None
    except (StoreError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None


def _confirm(run_id: str) -> None:
    if not interactive():
        typer.echo("cancel asks for confirmation and there is no terminal; pass --yes", err=True)
        raise typer.Exit(2)
    if not typer.confirm(f"ask for run {run_id} to be cancelled?"):
        typer.echo("nothing was recorded")
        raise typer.Exit(1)


def _post(client: ApiClient, path: str) -> Asked:
    reply = client.call("POST", path)
    return Asked(load(reply), reply.status == 202)


def _record(
    context: typer.Context,
    wanted: Wanted,
    run: str,
    store: Path | None,
    api_url: str | None,
    auth_dir: Path | None,
    confirmed: bool,
) -> None:
    client = client_for(context, store, api_url, auth_dir)
    backend = None if client is not None else file_backend(store or default_root())
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())

    def action() -> Asked:
        if client is not None:
            run_id = remote_resolve(client, run)
        else:
            assert backend is not None
            run_id = resolve(backend.records, run)
        if wanted is Wanted.CANCELLED and not confirmed:
            _confirm(run_id)
        if client is not None:
            return _post(client, f"/runs/{run_id}/{VERBS[wanted]}")
        assert backend is not None
        decided = backend.control.request(run_id, wanted, actor, datetime.now(UTC))
        return Asked(run_view(backend, decided.control), decided.changed)

    asked = _attempt(client, action)
    view = asked.view
    verb = VERBS[wanted]
    if not asked.changed:
        later = ", not applied yet" if view["pending"] else ""
        asked_at = when(view["requested_at"])
        typer.echo(f"{verb} was already asked for run {view['run_id']} {asked_at}{later}")
        return
    typer.echo(f"{verb} recorded for run {view['run_id']}")
    if not view["pending"]:
        typer.echo("the run needs no change, so the controller has nothing to apply")
        return
    after = "; the attempt in progress, if any, finishes first" if wanted is Wanted.PAUSED else ""
    typer.echo(f"the controller applies it at its next step{after}; {STAYS[wanted]}")


def _hold(
    context: typer.Context,
    paused: bool,
    store: Path | None,
    api_url: str | None,
    auth_dir: Path | None,
) -> None:
    client = client_for(context, store, api_url, auth_dir)
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    month = False

    def action() -> Asked:
        nonlocal month
        backend = None if client is not None else file_backend(store or default_root())
        if not paused:
            try:
                month = month_held(_store_record(client, backend))
            except Exception:
                month = False
        if client is not None:
            return _post(client, f"/control/{'pause' if paused else 'resume'}")
        assert backend is not None
        decided = backend.control.set_store(paused, actor, datetime.now(UTC))
        return Asked(decided.control.model_dump(mode="json"), decided.changed)

    asked = _attempt(client, action)
    verb = "pause" if paused else "resume"
    if not asked.changed:
        typer.echo(f"the store was already {'paused' if paused else 'not paused'}")
        return
    typer.echo(f"{verb} recorded for the whole store")
    typer.echo("the controller applies it at its next step; until then runs go on")
    if month:
        typer.echo(AGAIN)


def pause(
    context: typer.Context,
    run: Annotated[str | None, typer.Argument(help="Run id, or the start of one.")] = None,
    every: Annotated[bool, ALL] = False,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Ask for a run, or with --all the whole store, to be paused. Only records the request."""
    _one_or_all(context, Wanted.PAUSED, run, every, store, api_url, auth_dir)


def resume(
    context: typer.Context,
    run: Annotated[str | None, typer.Argument(help="Run id, or the start of one.")] = None,
    every: Annotated[bool, ALL] = False,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Ask for a paused run, or with --all the whole store, to go on. Only records the request."""
    _one_or_all(context, Wanted.RUNNING, run, every, store, api_url, auth_dir)


def cancel(
    context: typer.Context,
    run: RunArgument,
    yes: Annotated[bool, typer.Option("--yes", help="Do not ask for confirmation.")] = False,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Ask for a run to be cancelled. Only records the request."""
    _record(context, Wanted.CANCELLED, run, store, api_url, auth_dir, yes)


def _one_or_all(
    context: typer.Context,
    wanted: Wanted,
    run: str | None,
    every: bool,
    store: Path | None,
    api_url: str | None,
    auth_dir: Path | None,
) -> None:
    if (run is not None) == every:
        typer.echo("give a run, or --all and no run", err=True)
        raise typer.Exit(2)
    if run is None:
        _hold(context, wanted is Wanted.PAUSED, store, api_url, auth_dir)
    else:
        _record(context, wanted, run, store, api_url, auth_dir, True)


def _read(client: ApiClient, path: str) -> dict[str, Any]:
    data = client.json("GET", path, tries=1, timeout=READ_SECONDS)
    if not isinstance(data, dict):
        raise RemoteError(200, "bad_reply", "the API answered with something other than a record")
    return data


def _unread(what: str, error: Exception) -> None:
    """The one stderr line a failed note leaves; a missing route on an older API leaves none."""
    if isinstance(error, RemoteError) and error.status == 404:
        return
    known = (RemoteError, StoreError, AuthError, LoginRequiredError, OSError)
    reason = " ".join(str(error).split()) if isinstance(error, known) else type(error).__name__
    typer.echo(f"{what} was not read: {reason}", err=True)


def store_pause(client: ApiClient | None, backend: Backend | None) -> str | None:
    """'pause asked' and when while the store is paused. None otherwise, and when it is unread."""
    try:
        held = _store_record(client, backend)
        if held["paused"] is not True:
            return None
        if month_held(held):
            month = datetime.fromisoformat(held["changed_at"]).astimezone(UTC).strftime("%Y-%m")
            return f"held: the month's spending limit is reached ({month})"
        return f"pause asked {when(held['changed_at'])}"
    except Exception as error:
        _unread("the store's pause", error)
        return None


def run_note(client: ApiClient | None, backend: Backend | None, data: dict[str, Any]) -> str | None:
    """A line for the run's stored request: damaged, or asked and not yet applied."""
    try:
        if client is not None:
            held, damaged = data.get("control"), data.get("control_damaged") is True
        else:
            assert backend is not None
            try:
                control = backend.control.control(data["run"]["run_id"])
            except DamagedControlError:
                return DAMAGED
            held = None if control is None else run_view(backend, control)
            damaged = False
        if damaged:
            return DAMAGED
        if not isinstance(held, dict) or held.get("pending") is not True:
            return None
        return (
            f"{VERBS[Wanted(held['wanted'])]} asked {when(held['requested_at'])}, not applied yet"
        )
    except Exception as error:
        _unread("the run's control", error)
        return None


def status_notes(client: ApiClient | None, backend: Backend | None, data: dict[str, Any]) -> str:
    """The lines `status` adds under the report. A failure here never changes the command."""
    notes = [
        f"{label}{line}\n"
        for label, line in (
            ("control    ", run_note(client, backend, data)),
            ("store      ", store_pause(client, backend)),
        )
        if line
    ]
    return "".join(notes)
