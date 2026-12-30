"""What the commands share when they talk to the API instead of the file store."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import typer

from relay_cli.auth import (
    STOPS,
    AuthConfig,
    AuthError,
    ConfigError,
    LoginRequiredError,
    TokenStore,
    access_token,
    login_state,
    missing_settings,
    unusable_settings,
)
from relay_cli.config import (
    ENV_FILE_FLAG_META_KEY,
    ENV_FILE_META_KEY,
    CliConfig,
    from_environment,
)
from relay_cli.login_commands import settings_for, token_store
from relay_cli.options import absolute, flagged
from relay_cli.remote import ApiClient, RemoteError
from relay_domain.commandline import relay_command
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


def _root_flags(context: typer.Context) -> list[str]:
    """`--env-file` as the owner typed it; a flag of the program, so it goes before the command."""
    path = context.meta.get(ENV_FILE_META_KEY)
    if path is None or not context.meta.get(ENV_FILE_FLAG_META_KEY):
        return []
    return ["--env-file", str(absolute(path))]


def _from_environment(
    context: typer.Context, api_carried: bool, auth_dir: Path | None
) -> list[str]:
    """The variables a submit from another shell would need set, because no flag carries them."""
    names = [name for name in from_environment() if name != "RELAY_API_URL" or not api_carried]
    if auth_dir is not None and not flagged(context, "auth_dir"):
        names.append("RELAY_AUTH_DIR")
    if context.meta.get(ENV_FILE_META_KEY) is not None and not context.meta.get(
        ENV_FILE_FLAG_META_KEY
    ):
        names.append("RELAY_ENV_FILE")
    return names


def _auth_config(settings: CliConfig) -> AuthConfig:
    return AuthConfig.create(
        settings.auth_url, settings.client_id, settings.scopes, settings.issuer
    )


def _sign_in(settings: CliConfig, tokens: TokenStore) -> dict[str, Any]:
    """Whether a request would get as far as the API, by the checks `client_for` makes."""
    found: dict[str, Any] = {
        "ready": False,
        "state": STOPS,
        "missing": [],
        "problems": [],
        "login_needed": False,
    }
    try:
        config = _auth_config(settings)
    except ConfigError as error:
        missing = missing_settings(settings.auth_url, settings.client_id, settings.issuer)
        problems = unusable_settings(settings.auth_url, settings.issuer)
        if not missing and not problems:
            problems = [str(error)]
        return found | {"missing": missing, "problems": problems}
    try:
        state, reason = login_state(config, tokens, datetime.now(UTC))
    except OSError as error:
        return found | {"problems": [f"could not read the stored login: {error}"]}
    return found | {
        "ready": state != STOPS,
        "state": state,
        "problems": [reason] if reason else [],
        "login_needed": state == STOPS,
    }


def destination(
    context: typer.Context, store: Path | None, api_url: str | None, auth_dir: Path | None = None
) -> dict[str, Any]:
    """Where a submit from this shell goes, and whether it could sign in there.

    `flags` follow the command and `root_flags` precede it; together they carry every flag that
    chose the destination or the login. `environment` names what no flag carries.
    """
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
    chosen = ["--auth-dir", str(auth_dir)] if auth_dir and flagged(context, "auth_dir") else []
    return {
        "kind": "api",
        "host": host or "an address that has no host",
        "flags": [*again, *chosen],
        "auth_dir_flags": chosen,
        "root_flags": _root_flags(context),
        "url_hidden": hidden,
        "environment": _from_environment(context, bool(again), auth_dir),
        "sign_in": _sign_in(settings, token_store(context, auth_dir)),
    }


def client_for(
    context: typer.Context, store: Path | None, api_url: str | None, auth_dir: Path | None
) -> ApiClient | None:
    """A client for the API when one is configured and no file store was named, else None."""
    settings = api_settings(context, store, api_url)
    if settings is None or not settings.api_url:
        return None
    try:
        config = _auth_config(settings)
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
            typer.echo(f"the API did not accept the login; run {relay_command('login')}", err=True)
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
