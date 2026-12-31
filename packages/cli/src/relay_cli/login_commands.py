"""relay login, logout, and whoami."""

import webbrowser
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from relay_auth.verify import MAX_TIMESTAMP
from relay_cli.auth import (
    DEFAULT_SCOPES,
    AuthConfig,
    AuthError,
    ConfigError,
    Pkce,
    Tokens,
    TokenStore,
    authorize_url,
    check_callback,
    check_url,
    exchange_code,
    plain,
    require_client_id,
    revoke,
)
from relay_cli.callback import CALLBACK_PATH, CallbackListener, PortInUseError
from relay_cli.config import CliConfig, EnvFileError, resolve
from relay_cli.tokenstore import FileStore, default_directory
from relay_domain.commandline import relay_command

AuthUrlOption = Annotated[
    str | None,
    typer.Option(
        "--auth-url",
        envvar="RELAY_AUTH_URL",
        help="Hosted UI base URL, such as https://<domain>.auth.<region>.amazoncognito.com.",
    ),
]
IssuerOption = Annotated[
    str | None,
    typer.Option(
        "--issuer",
        envvar="RELAY_AUTH_ISSUER",
        help="Token issuer URL whose signing keys are trusted, such as "
        "https://cognito-idp.<region>.amazonaws.com/<user pool id>.",
    ),
]
ClientIdOption = Annotated[
    str | None,
    typer.Option("--client-id", envvar="RELAY_CLI_CLIENT_ID", help="The CLI app client id."),
]
ScopesOption = Annotated[
    str | None,
    typer.Option(
        "--scopes",
        envvar="RELAY_AUTH_SCOPES",
        help=f"Space separated scopes (default: {DEFAULT_SCOPES}). Set this when name_prefix is not relay.",
    ),
]
AuthDirOption = Annotated[
    Path | None,
    typer.Option(
        "--auth-dir",
        envvar="RELAY_AUTH_DIR",
        help="Directory holding the stored login. Defaults to ~/.relay/auth.",
    ),
]


def _fail(message: str, code: int) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code)


def settings_for(
    context: typer.Context,
    *,
    api_url: str | None = None,
    auth_url: str | None = None,
    issuer: str | None = None,
    client_id: str | None = None,
    scopes: str | None = None,
) -> CliConfig:
    try:
        return resolve(
            context,
            api_url=api_url,
            auth_url=auth_url,
            issuer=issuer,
            client_id=client_id,
            scopes=scopes,
        )
    except (EnvFileError, OSError, RuntimeError) as error:
        raise _fail(str(error), 2) from None


def token_store(context: typer.Context, auth_dir: Path | None) -> TokenStore:
    if isinstance(context.obj, TokenStore):
        return context.obj
    return FileStore(auth_dir or default_directory())


def login(
    context: typer.Context,
    auth_url: AuthUrlOption = None,
    client_id: ClientIdOption = None,
    issuer: IssuerOption = None,
    auth_dir: AuthDirOption = None,
    scopes: ScopesOption = None,
    port: Annotated[int, typer.Option(help="Loopback port for the redirect.")] = 8976,
    timeout: Annotated[float, typer.Option(help="Seconds to wait for the browser.")] = 300,
    no_browser: Annotated[bool, typer.Option(help="Print the URL without opening it.")] = False,
) -> None:
    """Sign in as the owner through the browser and keep the tokens in a private file."""
    settings = settings_for(
        context, auth_url=auth_url, issuer=issuer, client_id=client_id, scopes=scopes
    )
    try:
        config = AuthConfig.create(
            settings.auth_url, settings.client_id, settings.scopes, settings.issuer
        )
    except ConfigError as error:
        raise _fail(str(error), 2) from None
    pkce = Pkce.generate()
    try:
        with CallbackListener(port, pkce.state) as listener:
            redirect_uri = f"http://localhost:{listener.port}{CALLBACK_PATH}"
            url = authorize_url(config, redirect_uri, pkce)
            typer.echo("Open this URL to sign in:")
            typer.echo(url)
            if not no_browser:
                webbrowser.open(url)
            params = listener.wait(timeout)
    except PortInUseError as error:
        raise _fail(str(error), 2) from None
    if params is None:
        raise _fail(f"no sign-in arrived within {timeout:g} seconds", 1)
    now = datetime.now(UTC)
    try:
        code = check_callback(params, pkce.state)
        tokens = exchange_code(config, code, redirect_uri, pkce, now)
    except AuthError as error:
        raise _fail(str(error), 1) from None
    except OSError as error:
        raise _fail(f"could not reach the sign-in service: {error}", 2) from None
    try:
        token_store(context, auth_dir).set(config.client_id, tokens.dump())
    except OSError as error:
        raise _fail(f"could not store the login: {error}", 2) from None
    typer.echo(f"logged in as {_shown(tokens.email)}")


def _shown(email: str | None) -> str:
    return plain(email) if email else "an unnamed account"


def _expiry(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not 0 <= value <= MAX_TIMESTAMP:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _stored(context: typer.Context, client_id: str, auth_dir: Path | None) -> Tokens | None:
    try:
        return Tokens.load(token_store(context, auth_dir).get(client_id))
    except OSError as error:
        raise _fail(f"could not read the stored login: {error}", 2) from None


def logout(
    context: typer.Context,
    auth_url: AuthUrlOption = None,
    client_id: ClientIdOption = None,
    auth_dir: AuthDirOption = None,
) -> None:
    """Remove the stored login and ask the provider to revoke its refresh token."""
    settings = settings_for(context, auth_url=auth_url, client_id=client_id)
    try:
        account = require_client_id(settings.client_id)
    except ConfigError as error:
        raise _fail(str(error), 2) from None
    base = None
    if settings.auth_url:
        try:
            base = check_url(settings.auth_url)
        except ConfigError as error:
            typer.echo(f"warning: {error}; the token was not revoked", err=True)
    try:
        stored = Tokens.load(token_store(context, auth_dir).get(account))
    except OSError as error:
        typer.echo(f"warning: {error}; the token was not revoked", err=True)
        stored = None
    if stored is not None and stored.refresh_token:
        if base is None:
            typer.echo("warning: RELAY_AUTH_URL is not set, so the token was not revoked", err=True)
        else:
            try:
                revoke(base, account, stored.refresh_token)
            except Exception as error:
                typer.echo(f"warning: {plain(str(error)) or type(error).__name__}", err=True)
    try:
        token_store(context, auth_dir).delete(account)
    except OSError as error:
        raise _fail(f"could not remove the stored login: {error}", 2) from None
    typer.echo("logged out")


def whoami(
    context: typer.Context, client_id: ClientIdOption = None, auth_dir: AuthDirOption = None
) -> None:
    """Show who is logged in and when the access token expires."""
    try:
        account = require_client_id(settings_for(context, client_id=client_id).client_id)
    except ConfigError as error:
        raise _fail(str(error), 2) from None
    stored = _stored(context, account, auth_dir)
    if stored is None:
        raise _fail(f"no one is logged in; run {relay_command('login')}", 1)
    expires = _expiry(stored.expires_at)
    if expires is None:
        raise _fail(f"the stored login has an unusable expiry; run {relay_command('login')}", 1)
    verb = "expires" if expires > datetime.now(UTC) else "expired"
    typer.echo(_shown(stored.email))
    typer.echo(f"access token {verb} {expires:%Y-%m-%d %H:%M:%S} UTC")
