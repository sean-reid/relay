"""~/.relay/env, the KEY=value file of settings read when the environment lacks them."""

import contextlib
import os
import secrets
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


def set_value(path: Path, key: str, value: str) -> None:
    """Add or replace the one `key=value` line, keeping every other byte, by an atomic rename.

    The file ends up 0600. A symlink, a file others could read or write, and a file that does not
    parse are refused and left as they are.
    """
    if value != value.strip() or value.splitlines() != [value]:
        raise EnvFileError(f"{key} must be one line with no space at either end")
    if value[:1] in ("'", '"'):
        raise EnvFileError(f"{key} must not start with a quote")
    directory = _open_parent(path, create=True)
    assert directory is not None
    try:
        found = _read_at(directory, path)
        text = "" if found is None else found[0]
        if found is not None:
            _require_private(path, found[1].st_mode, {key, *parse(text, path)})
        data = _with_line(text, key, value).encode()
        parse(data.decode(), path)
        if len(data) > MAX_BYTES:
            raise EnvFileError(f"{path} would be larger than {MAX_BYTES} bytes")
        _replace(directory, path, data, None if found is None else found[1])
    except OSError as error:
        raise EnvFileError(f"cannot write {path}: {error.strerror}") from None
    finally:
        os.close(directory)


def _require_private(path: Path, mode: int, keys: set[str]) -> None:
    if mode & 0o077 and keys.intersection(SECRET_KEYS):
        raise EnvFileError(f"others can read {path}; run: chmod 600 {path}")


def _with_line(text: str, key: str, value: str) -> str:
    """`text` with its `key` line replaced, or one added; lines split as `parse` splits them."""
    lines = text.splitlines(keepends=True)
    for number, line in enumerate(lines):
        bare = line.strip()
        if not bare.startswith("#") and bare.partition("=")[0].strip() == key:
            ending = line[len(line.splitlines()[0]) :]
            lines[number] = f"{key}={value}{ending}"
            return "".join(lines)
    newline = "\r\n" if "\r\n" in text else "\n"
    if lines and lines[-1].splitlines() == [lines[-1]]:
        lines.append(newline)
    return "".join([*lines, f"{key}={value}{newline}"])


def _replace(directory: int, path: Path, data: bytes, read_as: os.stat_result | None) -> None:
    temporary = f".{path.name}.{secrets.token_hex(8)}.tmp"
    descriptor = os.open(
        temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if _changed(directory, path.name, read_as):
            raise EnvFileError(f"{path} changed while it was being written; run the command again")
        os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
    # The new file is in place, so a failure here must not read as nothing written.
    with contextlib.suppress(OSError):
        os.fsync(directory)


def _changed(directory: int, name: str, read_as: os.stat_result | None) -> bool:
    try:
        now = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return read_as is not None
    return read_as is None or any(
        getattr(now, field) != getattr(read_as, field)
        for field in ("st_ino", "st_size", "st_mtime_ns", "st_mode")
    )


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
    directory = _open_parent(path, create=False)
    if directory is None:
        return None
    try:
        found = _read_at(directory, path)
    finally:
        os.close(directory)
    return None if found is None else (found[0], found[1].st_mode)


def _open_parent(path: Path, *, create: bool) -> int | None:
    """A descriptor of the file's safe parent; None when there is none and `create` is off."""
    parent = path.parent
    try:
        if create:
            parent.mkdir(mode=0o700, exist_ok=True)
        directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if create:
            raise EnvFileError(f"cannot make {parent}: its parent is missing") from None
        return None
    except OSError as error:
        raise EnvFileError(f"cannot use {parent} for the env file: {error.strerror}") from None
    try:
        require_safe_parent(parent, os.fstat(directory))
    except UnsafeParentError as error:
        os.close(directory)
        raise EnvFileError(str(error)) from None
    return directory


def _read_at(directory: int, path: Path) -> tuple[str, os.stat_result] | None:
    try:
        descriptor = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return None
    except OSError as error:
        raise EnvFileError(f"cannot read {path}: {error.strerror}") from None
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
        return data.decode("utf-8"), info
    except UnicodeDecodeError:
        raise EnvFileError(f"{path} is not UTF-8 text") from None
