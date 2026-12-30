"""~/.relay/env, the KEY=value file of settings read when the environment lacks them."""

import os
import stat
from pathlib import Path

MAX_BYTES = 65536
ENV_KEYS = (
    "RELAY_API_URL",
    "RELAY_AUTH_URL",
    "RELAY_AUTH_ISSUER",
    "RELAY_CLI_CLIENT_ID",
    "RELAY_AUTH_SCOPES",
)
WORKER_KEYS = ("RELAY_PROVIDER_API_KEY",)
NOTIFY_KEYS = ("RELAY_NTFY_TOPIC", "RELAY_NTFY_URL", "RELAY_NTFY_TOKEN")
SECRET_KEYS = (*WORKER_KEYS, "RELAY_NTFY_TOPIC", "RELAY_NTFY_TOKEN")
MAX_SHOWN_KEY = 40


class EnvFileError(ValueError):
    """The env file is unsafe or does not parse."""


class UnsafeParentError(ValueError):
    """A directory that others could swap files in."""


def require_safe_parent(parent: Path, info: os.stat_result) -> None:
    sticky = bool(info.st_mode & stat.S_ISVTX)
    if info.st_uid != os.getuid() and not (info.st_uid == 0 and sticky):
        raise UnsafeParentError(
            f"the parent {parent} is owned by uid {info.st_uid}; use a directory you own"
        )
    if info.st_mode & 0o022 and not sticky:
        mode = stat.S_IMODE(info.st_mode)
        raise UnsafeParentError(
            f"the parent {parent} is mode {mode:04o}, writable by others; run: chmod go-w {parent}"
        )


def default_path() -> Path:
    return Path.home() / ".relay" / "env"


def read(path: Path) -> dict[str, str]:
    found = _read_text(path)
    if found is None:
        return {}
    text, mode = found
    values = parse(text, path)
    for key in SECRET_KEYS:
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
        if key not in (*ENV_KEYS, *WORKER_KEYS, *NOTIFY_KEYS):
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
        except UnsafeParentError as error:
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
