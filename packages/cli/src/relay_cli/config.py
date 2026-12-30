"""Settings agentctl and relay-worker read from ~/.relay/env when the environment lacks them."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import typer

from relay_store.envfile import (
    ENV_KEYS,
    WORKER_KEYS,
    EnvFileError,
    default_path,
    parse,
    read,
)

__all__ = [
    "ENV_FILE_FLAG_META_KEY",
    "ENV_FILE_META_KEY",
    "ENV_KEYS",
    "WORKER_KEYS",
    "CliConfig",
    "EnvFileError",
    "default_path",
    "from_environment",
    "load",
    "parse",
    "read",
    "resolve",
]

ENV_FILE_META_KEY = "relay.env_file"
ENV_FILE_FLAG_META_KEY = "relay.env_file_is_flag"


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


def load(path: Path, environ: Mapping[str, str] | None = None) -> CliConfig:
    """The file's values, with any of the five keys set in the environment taking precedence."""
    environ = os.environ if environ is None else environ
    values = read(path)
    for key in ENV_KEYS:
        if environ.get(key):
            values[key] = environ[key]
    return CliConfig.from_values(values)
