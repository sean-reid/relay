"""Arguments and options several relay commands take."""

import shlex
from pathlib import Path
from typing import Annotated

import typer

from relay_domain.commandline import relay_command

StoreOption = Annotated[
    Path | None,
    typer.Option(
        "--store",
        envvar="RELAY_STORE",
        help="Directory holding submitted inputs and runs. Defaults to ~/.relay/store.",
    ),
]
RunArgument = Annotated[str, typer.Argument(help="Run id, or the start of one.")]


def flagged(context: typer.Context, name: str) -> bool:
    """Whether the option was typed on the command line, not read from its variable or default."""
    source = context.get_parameter_source(name)
    return source is not None and source.name == "COMMANDLINE"


def absolute(path: Path) -> Path:
    """The path from the root with every component kept, `..` included, so the file the shell
    would open through a symlink is the file a command that runs elsewhere opens."""
    return path.absolute()


def prepare_command(path: Path, repo: Path | None) -> str:
    """The prepare command for a hint; REPO stands in where the checkout is not known."""
    where = shlex.quote(str(repo)) if repo is not None else "REPO"
    return f"{relay_command('prepare')} {shlex.quote(str(path))} --repo {where}"


def require_direct_store(context: typer.Context, store: Path | None, command: str) -> None:
    """Refuse, before any store is built, a command that reads the store directly when an API
    URL is configured and no store was chosen, which would silently read the default one."""
    from relay_cli.login_commands import settings_for
    from relay_store.backend import selects_cloud

    if store is None and not selects_cloud(store) and settings_for(context).api_url:
        typer.echo(
            f"{command} works on the file store only; an API URL is configured, so pass --store",
            err=True,
        )
        raise typer.Exit(2)
