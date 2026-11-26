"""Settings the CLI reads from ~/.relay/env when the environment does not set them."""

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from relay_cli.tokenstore import TokenStoreError, require_safe_parent

MAX_BYTES = 65536
ENV_KEYS = (
    "RELAY_API_URL",
    "RELAY_AUTH_URL",
    "RELAY_AUTH_ISSUER",
    "RELAY_CLI_CLIENT_ID",
    "RELAY_AUTH_SCOPES",
)
OPTION_FOR_KEY = {
    "RELAY_AUTH_URL": "auth_url",
    "RELAY_AUTH_ISSUER": "issuer",
    "RELAY_CLI_CLIENT_ID": "client_id",
    "RELAY_AUTH_SCOPES": "scopes",
}
CONFIG_META_KEY = "relay.config"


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

    def option_defaults(self) -> dict[str, str]:
        """Defaults keyed by command parameter name; flags outrank them."""
        found = {name: getattr(self, name) for name in OPTION_FOR_KEY.values()}
        return {name: value for name, value in found.items() if value}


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
    text = _read_text(path)
    return {} if text is None else parse(text, path)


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
        if key not in ENV_KEYS:
            raise EnvFileError(f"{path}:{number}: {key!r} is not a setting agentctl reads")
        if key in values:
            raise EnvFileError(f"{path}:{number}: {key} is set twice")
        values[key] = _unquoted(value.strip(), path, number)
    return values


def _unquoted(value: str, path: Path, number: int) -> str:
    if value[:1] in ("'", '"'):
        if len(value) < 2 or value[-1] != value[0]:
            raise EnvFileError(f"{path}:{number}: unbalanced quote")
        return value[1:-1]
    return value


def _read_text(path: Path) -> str | None:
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
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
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
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise EnvFileError(f"{path} is not UTF-8 text") from None
