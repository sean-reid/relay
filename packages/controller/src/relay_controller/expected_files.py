"""Bounded, symlink-free reads of a check's own tree copy, and which of its files are trusted."""

import os
import stat
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from relay_domain.identifiers import fold, glob_covers

MAX_FILE_BYTES = 1 << 20
MAX_FILES = 2000
MAX_ENTRIES = 50_000
MAX_DEPTH = 40
MAX_TOTAL_BYTES = 64 << 20
OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


def read_regular(path: Path, limit: int) -> bytes | None:
    """The bytes of a regular file, opened without following a link or waiting on it, or None when
    it is anything else, cannot be read or is longer than `limit`."""
    try:
        descriptor = os.open(path, OPEN_FLAGS)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = handle.read(limit + 1)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    return None if len(data) > limit else data


@dataclass(frozen=True, order=True)
class ExpectedTest:
    """A test a check should run. `group` is the binary or file that runs it."""

    group: str
    name: str


class Trust:
    """Files the candidate cannot change: protected by the check's patterns or landed by its
    held-out overlay."""

    def __init__(self, protected: Iterable[str], landed: Collection[str]) -> None:
        self._protected = tuple(protected)
        self._landed = frozenset(fold(path) for path in landed)

    def __call__(self, path: str) -> bool:
        return fold(path) in self._landed or any(
            glob_covers(pattern, path) for pattern in self._protected
        )


class Reader:
    """Reads under `root` within fixed caps and never through a symlink. A file that is too big,
    unreadable or not UTF-8 reads as nothing."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._files = 0
        self._bytes = 0

    def _plain(self, relative: str) -> bool:
        path = self.root
        mode = 0
        for part in relative.split("/"):
            path = path / part
            try:
                mode = path.lstat().st_mode
            except OSError:
                return False
            if stat.S_ISLNK(mode):
                return False
        return stat.S_ISREG(mode)

    def _plain_directory(self, relative: str) -> bool:
        path = self.root
        mode = 0
        for part in relative.split("/"):
            path = path / part
            try:
                mode = path.lstat().st_mode
            except OSError:
                return False
            if stat.S_ISLNK(mode):
                return False
        return stat.S_ISDIR(mode)

    def read(self, relative: str) -> str | None:
        if self._files >= MAX_FILES or not self._plain(relative):
            return None
        data = read_regular(self.root / relative, MAX_FILE_BYTES)
        if data is None or self._bytes + len(data) > MAX_TOTAL_BYTES:
            return None
        self._files += 1
        self._bytes += len(data)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def exists(self, relative: str) -> bool:
        return self._plain(relative)

    def landed_paths(self) -> list[str]:
        """The paths an overlay put in place, which a directory walk does not see."""
        return []

    def children(self, relative: str) -> list[tuple[str, bool]]:
        """The entries of a directory as (name, is a plain directory); files are plain files."""
        found: list[tuple[str, bool]] = []
        if relative and not self._plain_directory(relative):
            return found
        try:
            with os.scandir(self.root / relative if relative else self.root) as entries:
                for entry in entries:
                    if len(found) >= MAX_ENTRIES:
                        break
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        found.append((entry.name, True))
                    elif entry.is_file(follow_symlinks=False):
                        found.append((entry.name, False))
        except OSError:
            return []
        return sorted(found)

    def walk(self, skip: Callable[[str], bool]) -> list[str]:
        """Every plain file under the root, as a relative path, past the directories `skip` names
        and within the entry and depth caps."""
        found: list[str] = []
        stack = [("", 0)]
        seen = 0
        while stack:
            directory, depth = stack.pop()
            entries = self.children(directory)
            if ("pyvenv.cfg", False) in entries:
                continue
            for name, is_directory in entries:
                seen += 1
                if seen > MAX_ENTRIES:
                    return found
                relative = f"{directory}/{name}" if directory else name
                if is_directory:
                    if depth < MAX_DEPTH and not skip(name):
                        stack.append((relative, depth + 1))
                else:
                    found.append(relative)
        return sorted(found)


class Overlay(Reader):
    """A reader of `root` in which the files of `landed` stand where their keys say, as a held-out
    overlay would put them, each read from its own place. A landed file is read the way any other
    is, within the same caps; a directory walk does not see them."""

    def __init__(self, root: Path, landed: Mapping[str, Path]) -> None:
        super().__init__(root)
        self._landed = {fold(path): source for path, source in landed.items()}
        self._paths = sorted(landed)

    def landed_paths(self) -> list[str]:
        return list(self._paths)

    def read(self, relative: str) -> str | None:
        source = self._landed.get(fold(relative))
        if source is None:
            return super().read(relative)
        return Reader(source.parent).read(source.name)

    def exists(self, relative: str) -> bool:
        source = self._landed.get(fold(relative))
        if source is None:
            return super().exists(relative)
        return Reader(source.parent).exists(source.name)
