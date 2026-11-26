"""agentctl: prepare, submit, and follow unattended runs."""

from pathlib import Path
from typing import Annotated

import typer

from relay_cli.gitio import GitError
from relay_cli.prepare import prepare as prepare_bundle

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)


@app.callback()
def _root() -> None:
    pass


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
) -> None:
    """Validate and package a handoff. Nothing leaves this machine and nothing runs."""
    if not (path / "run.yaml").is_file():
        typer.echo(f"{path} has no run.yaml", err=True)
        raise typer.Exit(2)
    try:
        result = prepare_bundle(path, repo, tuple(include or ()), tuple(exclude or ()))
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
