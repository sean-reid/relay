"""Settings agentctl and relay-worker read from ~/.relay/env when the environment lacks them."""

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import typer

from relay_cli.tokenstore import TokenStoreError, require_safe_parent

MAX_BYTES = 65536
ENV_KEYS = (
    "RELAY_API_URL",
    "RELAY_AUTH_URL",
    "RELAY_AUTH_ISSUER",
    "RELAY_CLI_CLIENT_ID",
    "RELAY_AUTH_SCOPES",
)
WORKER_KEYS = ("RELAY_PROVIDER_API_KEY",)
ENV_FILE_META_KEY = "relay.env_file"
ENV_FILE_FLAG_META_KEY = "relay.env_file_is_flag"
MAX_SHOWN_KEY = 40


class EnvFileError(ValueError):
    """The env file is unsafe or does not parse."""


@dataclass(frozen=True)
class CliConfig:
    api_url: str | None = None
    auth_url: str | None = None
    issuer: str | None = None
    client_id: str | None = None
    scopes: str | None = None

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> "CliConfig":
        return cls(
            api_url=values.get("RELAY_API_URL") or None,
            auth_url=values.get("RELAY_AUTH_URL") or None,
            issuer=values.get("RELAY_AUTH_ISSUER") or None,
            client_id=values.get("RELAY_CLI_CLIENT_ID") or None,
            scopes=values.get("RELAY_AUTH_SCOPES") or None,
        )


def resolve(
    context: typer.Context,
    *,
    api_url: str | None = None,
    auth_url: str | None = None,
    issuer: str | None = None,
    client_id: str | None = None,
    scopes: str | None = None,
) -> CliConfig:
    """Fill the settings a flag or the environment left unset from the env file, read on first use.

    Raises EnvFileError, or OSError or RuntimeError when the file's location cannot be resolved.
    """
    stored = context.meta.get(ENV_FILE_META_KEY)
    found = load(stored or default_path())
    return CliConfig(
        api_url=api_url or found.api_url,
        auth_url=auth_url or found.auth_url,
        issuer=issuer or found.issuer,
        client_id=client_id or found.client_id,
        scopes=scopes or found.scopes,
    )


def from_environment(environ: Mapping[str, str] | None = None) -> list[str]:
    """The settings variables the environment sets, which `load` lets win over the env file."""
    environ = os.environ if environ is None else environ
    return [key for key in ENV_KEYS if environ.get(key)]


def default_path() -> Path:
    return Path.home() / ".relay" / "env"


def load(path: Path, environ: Mapping[str, str] | None = None) -> CliConfig:
    """The file's values, with any of the five keys set in the environment taking precedence."""
    environ = os.environ if environ is None else environ
    values = read(path)
    for key in ENV_KEYS:
        if environ.get(key):
            values[key] = environ[key]
    return CliConfig.from_values(values)


def read(path: Path) -> dict[str, str]:
    found = _read_text(path)
    if found is None:
        return {}
    text, mode = found
    values = parse(text, path)
    for key in WORKER_KEYS:
        if key in values and mode & 0o077:
            raise EnvFileError(f"{path} holds {key} and others can read it; run: chmod 600 {path}")
    return values


def parse(text: str, path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        key = key.strip()
        if not separator or not key:
            raise EnvFileError(f"{path}:{number}: expected KEY=value")
        if key not in (*ENV_KEYS, *WORKER_KEYS):
            raise EnvFileError(f"{path}:{number}: {_shown(key)} is not a setting agentctl reads")
        if key in values:
            raise EnvFileError(f"{path}:{number}: {key} is set twice")
        values[key] = _unquoted(value.strip(), path, number)
    return values


def _shown(key: str) -> str:
    return repr(key if len(key) <= MAX_SHOWN_KEY else key[:MAX_SHOWN_KEY] + "...")


def _unquoted(value: str, path: Path, number: int) -> str:
    if value[:1] in ("'", '"'):
        if len(value) < 2 or value[-1] != value[0]:
            raise EnvFileError(f"{path}:{number}: unbalanced quote")
        return value[1:-1]
    return value


def _read_text(path: Path) -> tuple[str, int] | None:
    """The file's text and its mode bits, or None when there is no file."""
    parent = path.parent
    try:
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise EnvFileError(f"cannot use {parent} for the env file: {error.strerror}") from None
    try:
        try:
            require_safe_parent(parent, os.fstat(directory))
        except TokenStoreError as error:
            raise EnvFileError(str(error)) from None
        try:
            descriptor = os.open(
                path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
            )
        except FileNotFoundError:
            return None
        except OSError as error:
            raise EnvFileError(f"cannot read {path}: {error.strerror}") from None
    finally:
        os.close(directory)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise EnvFileError(f"{path} must be a regular file you own")
        if info.st_mode & 0o022:
            raise EnvFileError(f"{path} is writable by others; run: chmod go-w {path}")
    except BaseException:
        os.close(descriptor)
        raise
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise EnvFileError(f"{path} is larger than {MAX_BYTES} bytes")
    try:
        return data.decode("utf-8"), info.st_mode
    except UnicodeDecodeError:
        raise EnvFileError(f"{path} is not UTF-8 text") from None
