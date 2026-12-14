"""agentctl attempt: look at one attempt of a run on this machine."""

import re
from pathlib import Path
from typing import Annotated

import typer

from relay_cli.attempt import (
    ApiSource,
    Opened,
    OpenError,
    Source,
    StoreSource,
    open_attempt,
    summary,
    write_inside,
)
from relay_cli.attempt_text import log_path
from relay_cli.login_commands import AuthDirOption
from relay_cli.options import RunArgument, StoreOption, absolute
from relay_cli.remote import ApiClient
from relay_cli.remote_commands import ApiUrlOption, client_for, refused
from relay_domain.acceptance import CheckOutcome
from relay_domain.identifiers import SLUG_PATTERN
from relay_domain.text import shown
from relay_store.backend import file_backend
from relay_store.errors import StoreError
from relay_store.local import default_root

TAIL_LINES = 40
attempts = typer.Typer(no_args_is_help=True, help="Open one attempt of a run on this machine.")


def _source(client: ApiClient | None, store: Path | None) -> Source:
    if client is not None:
        return ApiSource(client)
    return StoreSource(file_backend(absolute(store) if store else default_root()))


def _rerun(opened: Opened, check_id: str) -> int:
    from relay_controller.dockerio import SandboxError
    from relay_controller.environments import UnknownEnvironmentError
    from relay_controller.prove_runner import DockerUnavailableError
    from relay_controller.recheck import RecheckError, recheck
    from relay_controller.workspace import WorkspaceError
    from relay_store.gitio import GitError

    try:
        done = recheck(opened.view, check_id, opened.directory)
    except (
        RecheckError,
        DockerUnavailableError,
        SandboxError,
        UnknownEnvironmentError,
        WorkspaceError,
        GitError,
        OSError,
    ) as error:
        typer.echo(f"the check could not be run: {shown(str(error))}", err=True)
        raise typer.Exit(2) from None
    record = done.record
    try:
        rerun = write_inside(
            opened.directory, log_path(check_id).replace(".log", ".rerun.log"), done.log
        )
    except OpenError as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    recorded = next(
        (item for item in opened.view.attempt.checks if item.check_id == check_id), None
    )
    status = f", exit status {record.exit_status}" if record.exit_status is not None else ""
    typer.echo(f"check {check_id}: {record.outcome.value}{status}")
    if record.detail:
        typer.echo(f"  {shown(record.detail)}")
    if recorded is not None:
        same = (recorded.outcome, recorded.exit_status) == (record.outcome, record.exit_status)
        typer.echo(
            "  the same as the recorded run"
            if same
            else f"  not the recorded run, which was {recorded.outcome.value}"
            + (f", exit status {recorded.exit_status}" if recorded.exit_status is not None else "")
        )
    lines = shown(done.log.decode(errors="replace")).splitlines()
    for line in lines[-TAIL_LINES:]:
        typer.echo(f"  | {line}")
    typer.echo(f"  log     {rerun}")
    return 0 if record.outcome is CheckOutcome.PASSED else 1


@attempts.command("open")
def open_command(
    context: typer.Context,
    run: RunArgument,
    task: Annotated[str, typer.Argument(help="Task id.")],
    attempt: Annotated[
        int | None, typer.Argument(min=1, help="Attempt number; the task's last by default.")
    ] = None,
    into: Annotated[
        Path | None,
        typer.Option(
            "--into",
            help="Directory to create for the checkout; it must not exist. Defaults to a new "
            "directory in the temporary directory.",
        ),
    ] = None,
    repo: Annotated[
        Path, typer.Option(help="Checkout of the run's repository that holds its source commit.")
    ] = Path(),
    run_check: Annotated[
        str | None,
        typer.Option(
            "--run-check",
            help="After opening, run this command check on the attempt's commit in the sandbox "
            "image the worker ran it in, with the dependencies the run had mounted. Needs Docker. "
            "Exits 0 when the check passes and 1 when it does not.",
        ),
    ] = None,
    store: StoreOption = None,
    api_url: ApiUrlOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Check out an attempt's commit in a new directory, with the check that failed beside it.

    The directory is a clone of --repo with the attempt's commit on branch relay/ATTEMPT, on top
    of its base. RELAY-ATTEMPT.md in it names the check that failed, its command, the image it ran
    in and the command that runs it there, and .relay-attempt/ holds the recorded logs and the
    check definitions. Held-out check files are never written to it.

    The commit comes from the bundle the store kept when the attempt was rejected, or with the
    task's accepted commit; one the store did not keep cannot be opened. With an API URL
    configured and no --store the attempt is read through the API, which serves bundles of up to
    4 MiB and logs of up to 1 MiB with their tail kept; --run-check also writes a fresh log.
    """
    if not re.fullmatch(SLUG_PATTERN, task):
        typer.echo(f"{shown(task)} is not a task id", err=True)
        raise typer.Exit(2)
    try:
        client = client_for(context, store, api_url, auth_dir)
        with refused():
            opened = open_attempt(
                _source(client, store),
                run,
                task,
                attempt,
                absolute(repo),
                absolute(into) if into else None,
                run_check,
            )
    except OpenError as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError) as error:
        typer.echo(shown(str(error)), err=True)
        raise typer.Exit(2) from None
    for line in summary(opened):
        typer.echo(line)
    if run_check is not None:
        raise typer.Exit(_rerun(opened, run_check))
