"""Owner login storage: one JSON file per client id in a private directory."""

import contextlib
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


class TokenStoreError(OSError):
    """The login file or its directory is unsafe or unusable."""


def default_directory() -> Path:
    return Path.home() / ".relay" / "auth"


class FileStore:
    """Entries live in a 0700 directory you own, as 0600 files written by atomic rename."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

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
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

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
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            descriptor = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise self._unsafe(f"cannot use the parent directory: {error.strerror}") from None
        info = os.fstat(descriptor)
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            os.close(descriptor)
            raise self._unsafe("the parent directory is writable by others")
        return descriptor

    def _require_private(self, info: os.stat_result, *, regular: bool, strict: bool = True) -> None:
        kind = stat.S_ISREG(info.st_mode) if regular else stat.S_ISDIR(info.st_mode)
        if not kind or info.st_uid != os.getuid() or (strict and info.st_mode & 0o077):
            what = "file" if regular else "directory"
            want = "0600" if regular else "0700"
            raise self._unsafe(f"the login {what} must be {want} and owned by you")

    def _unsafe(self, message: str) -> TokenStoreError:
        return TokenStoreError(f"{message} ({self._directory})")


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
