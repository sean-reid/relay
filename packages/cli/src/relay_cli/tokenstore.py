"""Owner login storage: one JSON file per client id in a private directory."""

import contextlib
import errno
import fcntl
import hashlib
import os
import secrets
import stat
import time
from collections.abc import Iterator
from pathlib import Path

MAX_BYTES = 65536
LOCK_ATTEMPTS = 50
LOCK_WAIT_SECONDS = 90.0
LOCK_POLL_SECONDS = 0.05


class TokenStoreError(OSError):
    """The login file or its directory is unsafe or unusable."""


def default_directory() -> Path:
    return Path.home() / ".relay" / "auth"


class FileStore:
    """Entries live in a 0700 directory you own, as 0600 files written by atomic rename."""

    def __init__(self, directory: Path, lock_timeout: float = LOCK_WAIT_SECONDS) -> None:
        self._directory = directory
        self._lock_timeout = lock_timeout

    def get(self, account: str) -> str | None:
        directory = self._open_directory(create=False)
        if directory is None:
            return None
        try:
            try:
                descriptor = os.open(_name(account), os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            except FileNotFoundError:
                return None
            except OSError as error:
                raise self._unsafe(f"cannot read the login file: {error.strerror}") from None
            with os.fdopen(descriptor, "rb") as handle:
                self._require_private(os.fstat(handle.fileno()), regular=True)
                return handle.read(MAX_BYTES).decode("utf-8", "replace")
        finally:
            os.close(directory)

    def set(self, account: str, value: str) -> None:
        directory = self._open_directory(create=True)
        assert directory is not None
        name = _name(account)
        temporary = f"{name}.{secrets.token_hex(8)}.tmp"
        try:
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(value.encode())
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory)
                raise
        finally:
            os.close(directory)

    def delete(self, account: str) -> None:
        directory = self._open_directory(create=False, private=False)
        if directory is None:
            return
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(_name(account), dir_fd=directory)
        finally:
            os.close(directory)

    @contextlib.contextmanager
    def exclusive(self) -> Iterator[None]:
        """Hold a lock so two commands never spend one refresh token."""
        directory = self._open_directory(create=True)
        assert directory is not None
        try:
            descriptor = _open_lock(directory)
        finally:
            os.close(directory)
        try:
            self._lock(descriptor)
            yield
        finally:
            os.close(descriptor)

    def _lock(self, descriptor: int) -> None:
        cutoff = time.monotonic() + self._lock_timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= cutoff:
                    raise TokenStoreError(
                        f"another agentctl command has held the login lock for over "
                        f"{self._lock_timeout:g}s; wait for it, or stop it and try again "
                        f"({self._directory})"
                    ) from None
                time.sleep(LOCK_POLL_SECONDS)

    def _open_directory(self, *, create: bool, private: bool = True) -> int | None:
        """Open the directory by a descriptor taken through a checked parent.

        private=False still refuses symlinks and foreign owners but tolerates loose mode bits,
        which only matters to the secrecy of what a read returns.
        """
        parent = self._open_parent(create=create)
        if parent is None:
            return None
        name = self._directory.name
        try:
            created = False
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=parent)
                    created = True
                except FileExistsError:
                    pass
            try:
                descriptor = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
                )
            except FileNotFoundError:
                return None
            except OSError as error:
                raise self._unsafe(f"cannot open the login directory: {error.strerror}") from None
        finally:
            os.close(parent)
        try:
            if created:
                os.fchmod(descriptor, 0o700)
            self._require_private(os.fstat(descriptor), regular=False, strict=private)
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    def _open_parent(self, *, create: bool) -> int | None:
        parent = self._directory.parent
        if create:
            _make_levels(parent)
        try:
            descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as error:
            if error.errno in (errno.ELOOP, errno.ENOTDIR) and parent.is_symlink():
                raise TokenStoreError(
                    f"the parent {parent} is a symlink; point RELAY_AUTH_DIR at a real directory"
                ) from None
            raise TokenStoreError(f"cannot use the parent {parent}: {error.strerror}") from None
        info = os.fstat(descriptor)
        try:
            self._require_safe_parent(parent, info)
        except TokenStoreError:
            os.close(descriptor)
            raise
        return descriptor

    @staticmethod
    def _require_safe_parent(parent: Path, info: os.stat_result) -> None:
        sticky = bool(info.st_mode & stat.S_ISVTX)
        if info.st_uid != os.getuid() and not (info.st_uid == 0 and sticky):
            raise TokenStoreError(
                f"the parent {parent} is owned by uid {info.st_uid}; use a directory you own"
            )
        if info.st_mode & 0o022 and not sticky:
            mode = stat.S_IMODE(info.st_mode)
            raise TokenStoreError(
                f"the parent {parent} is mode {mode:04o}, writable by others; "
                f"run: chmod go-w {parent}"
            )

    def _require_private(self, info: os.stat_result, *, regular: bool, strict: bool = True) -> None:
        kind = stat.S_ISREG(info.st_mode) if regular else stat.S_ISDIR(info.st_mode)
        if not kind or info.st_uid != os.getuid() or (strict and info.st_mode & 0o077):
            what = "file" if regular else "directory"
            want = "0600" if regular else "0700"
            raise self._unsafe(f"the login {what} must be {want} and owned by you")

    def _unsafe(self, message: str) -> TokenStoreError:
        return TokenStoreError(f"{message} ({self._directory})")


def _make_levels(directory: Path) -> None:
    """Create each missing level of directory as 0700, whatever the umask."""
    missing = []
    level = directory
    while not os.path.lexists(level):
        missing.append(level)
        level = level.parent
    for level in reversed(missing):
        try:
            os.mkdir(level, 0o700)
        except FileExistsError:
            continue
        descriptor = os.open(level, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(descriptor, 0o700)
        finally:
            os.close(descriptor)


def _open_lock(directory: int) -> int:
    """Create-or-open the lock file; macOS can answer ENOENT while another opener creates it."""
    for attempt in range(LOCK_ATTEMPTS):
        try:
            return os.open(".lock", os.O_RDWR | os.O_CREAT, 0o600, dir_fd=directory)
        except FileNotFoundError:
            if attempt == LOCK_ATTEMPTS - 1:
                raise
            time.sleep(0.001)
    raise AssertionError("unreachable")


def _name(account: str) -> str:
    return hashlib.sha256(account.encode()).hexdigest()[:32] + ".json"
