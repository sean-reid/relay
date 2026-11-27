"""agentctl: prepare, submit, and follow unattended runs."""

import getpass
import json
import os
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any

import typer

from relay_cli.config import ENV_FILE_META_KEY
from relay_cli.github_app import AppSession, configuration
from relay_cli.login_commands import login, logout, whoami
from relay_cli.prepare import prepare as prepare_bundle
from relay_cli.publish import GitHubCli, PublishError, refuse_option_like
from relay_cli.publish import publish as publish_run
from relay_cli.submit import SubmitError
from relay_cli.submit import submit as submit_bundle
from relay_domain.events import Actor, ActorKind, StaleVersionError
from relay_domain.loading import explain
from relay_domain.states import RunState
from relay_store import report as reports
from relay_store.backend import Backend, file_backend
from relay_store.errors import IdempotencyConflictError, StoreError
from relay_store.gitio import GitError
from relay_store.local import default_root
from relay_store.records import resolve


class Identity(StrEnum):
    APP = "app"
    OWNER = "owner"


StoreOption = Annotated[
    Path | None,
    typer.Option(
        "--store",
        envvar="RELAY_STORE",
        help="Directory holding submitted inputs and runs. Defaults to ~/.relay/store.",
    ),
]
RunArgument = Annotated[str, typer.Argument(help="Run id, or the start of one.")]

app = typer.Typer(
    no_args_is_help=True, add_completion=False, help=__doc__, pretty_exceptions_show_locals=False
)


@app.callback()
def _root(
    context: typer.Context,
    env_file: Annotated[
        Path | None,
        typer.Option(
            "--env-file",
            envvar="RELAY_ENV_FILE",
            help="File of KEY=value settings read when the environment lacks them. "
            "Defaults to ~/.relay/env.",
        ),
    ] = None,
) -> None:
    context.meta[ENV_FILE_META_KEY] = env_file


app.command()(login)
app.command()(logout)
app.command()(whoami)


@app.command()
def prepare(
    path: Annotated[Path, typer.Argument(help="Handoff directory holding run.yaml.")],
    repo: Annotated[Path, typer.Option(help="Checkout the handoff refers to.")] = Path(),
    include: Annotated[
        list[str] | None,
        typer.Option(
            help="Changed or untracked path to capture. Repeatable; a directory covers its files."
        ),
    ] = None,
    exclude: Annotated[
        list[str] | None,
        typer.Option(help="Changed path to leave out on purpose. Repeatable."),
    ] = None,
    owner_email: Annotated[
        list[str] | None,
        typer.Option(
            help="Address a checkpoint of uncommitted work may carry, as author and committer. "
            "Repeatable (default: $RELAY_OWNER_EMAIL, comma separated)."
        ),
    ] = None,
) -> None:
    """Validate and package a handoff. Nothing leaves this machine and nothing runs."""
    if not (path / "run.yaml").is_file():
        typer.echo(f"{path} has no run.yaml", err=True)
        raise typer.Exit(2)
    try:
        owners = tuple(owner_email or os.environ.get("RELAY_OWNER_EMAIL", "").split(","))
        result = prepare_bundle(path, repo, tuple(include or ()), tuple(exclude or ()), owners)
    except (GitError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    for warning in result.warnings:
        typer.echo(f"warning: {warning}", err=True)
    for problem in result.problems:
        typer.echo(f"problem: {problem}", err=True)
    typer.echo(f"report: {path / 'preflight.md'}")
    if not result.ready or result.index is None:
        raise typer.Exit(1)
    typer.echo(f"ready  content sha256 {result.index.content_sha256}")


@app.command()
def submit(
    path: Annotated[Path, typer.Argument(help="Prepared handoff directory.")],
    store: StoreOption = None,
    idempotency_key: Annotated[
        str | None,
        typer.Option(
            help="Names this submission. The same key always returns the same run; "
            "by default the key is the bundle's content hash, so pass a new one "
            "to queue an unchanged bundle again."
        ),
    ] = None,
) -> None:
    """Store a prepared bundle unchanged and queue it as a run."""
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    try:
        backend = _open(store)
        result = submit_bundle(
            path, backend.records, backend.inputs, actor, datetime.now(UTC), idempotency_key
        )
    except SubmitError as error:
        for problem in error.problems:
            typer.echo(f"problem: {problem}", err=True)
        typer.echo("nothing was queued; run agentctl prepare again", err=True)
        raise typer.Exit(1) from None
    except IdempotencyConflictError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    note = "" if result.created else "  (already submitted)"
    typer.echo(f"run {result.run.run_id}  {result.run.state.value}{note}")


@app.command()
def status(run: RunArgument, store: StoreOption = None) -> None:
    """Show where a run stands."""
    typer.echo(reports.status(_report(run, store)), nl=False)


@app.command()
def report(
    run: RunArgument,
    store: StoreOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON, not Markdown.")] = False,
) -> None:
    """Print a run's report: its inputs, tasks, and history."""
    data = _report(run, store)
    if as_json:
        typer.echo(json.dumps(data, indent=2, sort_keys=True))
    else:
        typer.echo(reports.render(data), nl=False)


@app.command()
def publish(
    run: RunArgument,
    store: StoreOption = None,
    remote: Annotated[
        str | None,
        typer.Option(
            help="Where to push the run's branch. Defaults to git@github.com:<repository>.git."
        ),
    ] = None,
    identity: Annotated[
        Identity,
        typer.Option(
            "--as",
            help="app publishes as the GitHub App from RELAY_GITHUB_APP_ID and "
            "RELAY_GITHUB_APP_KEY_FILE; owner uses your SSH key and GitHub CLI login.",
        ),
    ] = Identity.APP,
) -> None:
    """Push a finished run's branch and open its pull request. Nothing is merged."""
    actor = Actor(kind=ActorKind.OWNER, id=getpass.getuser())
    session: AppSession | None = None
    try:
        refuse_option_like(remote)
        backend = _open(store)
        run = resolve(backend.records, run)
        record = backend.records.run(run)
        now = datetime.now(UTC)
        if identity is Identity.APP and record.state is not RunState.COMPLETED_WITH_PR:
            session = AppSession(record.repository, configuration())
            result = publish_run(
                backend.records,
                backend.inputs,
                backend.scratch,
                run,
                session,
                actor,
                now,
                remote,
                session.token,
                evidence=backend.evidence,
            )
        else:
            result = publish_run(
                backend.records,
                backend.inputs,
                backend.scratch,
                run,
                GitHubCli(),
                actor,
                now,
                remote,
                evidence=backend.evidence,
            )
    except (PublishError, StaleVersionError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except (StoreError, OSError, ValueError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    except Exception as error:
        typer.echo(f"publish failed unexpectedly ({type(error).__name__})", err=True)
        raise typer.Exit(1) from None
    finally:
        if session is not None:
            session.close()
    if record.state is not RunState.COMPLETED_WITH_PR:
        typer.echo(f"published as {identity.value}")
    typer.echo(f"{result.branch}  {result.url}")


def _open(store: Path | None) -> Backend:
    return file_backend(store or default_root())


def _report(run: str, store: Path | None) -> dict[str, Any]:
    try:
        backend = _open(store)
        return reports.build(
            backend.records, backend.inputs, backend.evidence, resolve(backend.records, run)
        )
    except ValueError as error:
        typer.echo(f"the store's record of {run} is damaged: {explain(error)}", err=True)
        raise typer.Exit(2) from None
    except (StoreError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
