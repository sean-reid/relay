"""What the commands share when they talk to the API instead of the file store."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import typer

from relay_cli.auth import AuthConfig, AuthError, ConfigError, LoginRequiredError, access_token
from relay_cli.config import CliConfig
from relay_cli.login_commands import settings_for, token_store
from relay_cli.remote import ApiClient, RemoteError
from relay_store.local import default_root

ApiUrlOption = Annotated[
    str | None,
    typer.Option(
        "--api-url",
        envvar="RELAY_API_URL",
        help="Control API base URL. Used when --store is not given; "
        "otherwise runs live in the file store.",
    ),
]


def api_settings(
    context: typer.Context, store: Path | None, api_url: str | None
) -> CliConfig | None:
    """The settings of the API a command talks to, None when it works on the file store."""
    if store is not None:
        return None
    settings = settings_for(context, api_url=api_url)
    return settings if settings.api_url else None


def _repeatable(url: str) -> bool:
    """Whether the URL can be printed in a command: no userinfo, query or fragment."""
    try:
        found = urlsplit(url)
    except ValueError:
        return False
    return "@" not in found.netloc and not found.query and not found.fragment


def destination(context: typer.Context, store: Path | None, api_url: str | None) -> dict[str, Any]:
    """Where a submit from this shell goes: the API's host, or a file store's path."""
    settings = api_settings(context, store, api_url)
    hidden = False
    if store is not None:
        again = ["--store", str(store)]
    elif api_url and _repeatable(api_url):
        again = ["--api-url", api_url]
    else:
        again, hidden = [], bool(api_url)
    if settings is None or not settings.api_url:
        return {"kind": "store", "path": str(store or default_root()), "flags": again}
    try:
        host = urlsplit(settings.api_url).hostname
    except ValueError:
        host = None
    return {
        "kind": "api",
        "host": host or "an address that has no host",
        "flags": again,
        "url_hidden": hidden,
    }


def client_for(
    context: typer.Context, store: Path | None, api_url: str | None, auth_dir: Path | None
) -> ApiClient | None:
    """A client for the API when one is configured and no file store was named, else None."""
    settings = api_settings(context, store, api_url)
    if settings is None or not settings.api_url:
        return None
    try:
        config = AuthConfig.create(
            settings.auth_url, settings.client_id, settings.scopes, settings.issuer
        )
    except ConfigError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(2) from None
    tokens = token_store(context, auth_dir)
    return ApiClient(settings.api_url, lambda: access_token(config, tokens, datetime.now(UTC)))


@contextmanager
def refused(invalid_hint: str | None = None) -> Iterator[None]:
    """Turn what a call to the API can raise into a message and an exit code.

    `invalid_hint` is printed after a 422, when the command has something to tell the owner.
    """
    try:
        yield
    except KeyboardInterrupt:
        typer.echo("interrupted", err=True)
        raise typer.Exit(130) from None
    except LoginRequiredError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except AuthError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except RemoteError as error:
        if error.status == 401:
            typer.echo("the API did not accept the login; run agentctl login", err=True)
            raise typer.Exit(1) from None
        typer.echo(str(error), err=True)
        for problem in error.problems:
            typer.echo(f"problem: {problem}", err=True)
        if error.status == 422 and invalid_hint:
            typer.echo(invalid_hint, err=True)
        raise typer.Exit(1 if error.status in (403, 409, 422) else 2) from None


def run_line(item: dict[str, Any]) -> str:
    """One listed run: its record, then its task counts and settled spend if it has a summary."""
    run, summary = item["run"], item["summary"]
    line = f"{run['run_id']}  {run['state']:<18}  {run['submitted_at']}  {run['project_id']}"
    if summary is None:
        return line
    tasks = summary.get("tasks") if isinstance(summary, dict) else None
    if not isinstance(tasks, dict) or not all(isinstance(n, int) for n in tasks.values()):
        return line
    return f"{line}  {tasks.get('accepted', 0)}/{sum(tasks.values())} tasks  ${summary.get('settled_usd')}"
