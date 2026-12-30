"""Copy a working tree into a sandbox and take the result back without trusting it."""

import contextlib
import filecmp
import os
import shutil
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.container_start import Finished
from relay_domain.identifiers import glob_covers

GIT = ".git"


class RefusedError(Exception):
    """What came out of a sandbox is not something a tree may hold: the candidate is at fault.
    `finished` says how the container ended, when one ran."""

    finished: Finished | None = None


def stage(tree: Path, copy: Path) -> None:
    """A plain copy of `tree` with no repository entry anywhere in it."""
    shutil.copytree(
        tree,
        copy,
        symlinks=True,
        ignore=lambda _directory, names: [name for name in names if name.lower() == GIT],
    )


@dataclass(frozen=True)
class Limits:
    max_bytes: int
    max_entries: int


def open_up(root: Path) -> None:
    """Give the owner back read, write and search on what a sandbox left in `root`."""
    pending = [root]
    root.chmod(root.lstat().st_mode | stat.S_IRWXU)
    while pending:
        with os.scandir(pending.pop()) as listing:
            for entry in listing:
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(mode):
                    os.chmod(entry.path, mode | stat.S_IRWXU)
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(mode):
                    os.chmod(entry.path, mode | stat.S_IRUSR)


def _unreadable(error: OSError) -> RefusedError:
    return RefusedError(f"{error.filename} cannot be read: {error.strerror}")


def prepare(root: Path) -> None:
    """Open up `root` for reading, refusing what cannot be opened."""
    try:
        open_up(root)
    except OSError as error:
        raise _unreadable(error) from error


@dataclass(frozen=True)
class Budget:
    """What a walk may count beyond `base_entries` and `base_bytes` before it stops."""

    label: str
    limits: Limits
    base_entries: int = 0
    base_bytes: int = 0

    def check(self, entries: int, size: int) -> None:
        if entries - self.base_entries > self.limits.max_entries:
            raise _refuse(self.label, f"holds more than {self.limits.max_entries} entries")
        if size - self.base_bytes > self.limits.max_bytes:
            raise _refuse(self.label, f"holds more than {self.limits.max_bytes} bytes")


def discarded(patterns: Sequence[str], relative: str) -> bool:
    """Whether `relative` is a path the patterns discard: a directory goes with what is under it."""
    return any(glob_covers(pattern, f"{relative}/x") for pattern in patterns)


def _entries(
    root: Path,
    skip_git: bool,
    budget: Budget | None = None,
    discard: Sequence[str] = (),
) -> dict[str, os.stat_result]:
    """Every entry under `root` by relative path, counted as it is found.

    With a budget the contents are untrusted: a failure to read becomes a refusal and the
    walk stops the moment a limit is crossed. A path `discard` matches is neither entered,
    counted nor returned.
    """
    found: dict[str, os.stat_result] = {}
    entries = size = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as listing:
                for entry in listing:
                    if skip_git and entry.name.lower() == GIT:
                        continue
                    relative = Path(entry.path).relative_to(root).as_posix()
                    if discard and discarded(discard, relative):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    found[relative] = info
                    entries += 1
                    if stat.S_ISREG(info.st_mode):
                        size += info.st_size
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    if budget is not None:
                        budget.check(entries, size)
        except OSError as error:
            if budget is None:
                raise
            raise _unreadable(error) from error
    return found


def _refuse(relative: str, why: str) -> RefusedError:
    return RefusedError(f"{relative} {why}")


def _size(found: dict[str, os.stat_result]) -> int:
    return sum(info.st_size for info in found.values() if stat.S_ISREG(info.st_mode))


def _check(
    tree: Path,
    copy: Path,
    before: dict[str, os.stat_result],
    after: dict[str, os.stat_result],
) -> None:
    for relative, info in after.items():
        if GIT in (part.lower() for part in relative.split("/")):
            raise _refuse(relative, "is a repository entry")
        mode = info.st_mode
        old = before.get(relative)
        was_link = old is not None and stat.S_ISLNK(old.st_mode)
        if stat.S_ISLNK(mode):
            if not was_link or os.readlink(copy / relative) != os.readlink(tree / relative):
                raise _refuse(relative, "is a new or changed symlink")
        elif was_link:
            raise _refuse(relative, "replaced a symlink")
        elif stat.S_ISREG(mode):
            if info.st_nlink > 1:
                raise _refuse(relative, "is a hard link")
            if not os.access(copy / relative, os.R_OK):
                raise _refuse(relative, "cannot be read")
        elif not stat.S_ISDIR(mode):
            raise _refuse(relative, "is not a regular file, directory, or symlink")


def _remove(path: Path) -> None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        path.rmdir()
    else:
        path.unlink()


def _same(source: Path, target: Path) -> bool:
    executable = bool(source.stat().st_mode & 0o111)
    kept = bool(target.stat().st_mode & 0o111)
    return executable == kept and filecmp.cmp(source, target, shallow=False)


def _depth(relative: str) -> int:
    return relative.count("/")


def _delete(tree: Path, gone: Iterable[str]) -> None:
    for relative in sorted(gone, key=_depth, reverse=True):
        with contextlib.suppress(OSError):
            _remove(tree / relative)


def _holds_discarded(tree: Path, relative: str, discard: Sequence[str]) -> bool:
    """Whether the directory `relative` in `tree` has a path the patterns discard under it."""
    if not discard:
        return False
    for directory, names, files in os.walk(tree / relative):
        inside = Path(directory).relative_to(tree).as_posix()
        if any(discarded(discard, f"{inside}/{name}") for name in (*names, *files)):
            return True
    return False


def merge(tree: Path, copy: Path, limits: Limits, discard: Sequence[str] = ()) -> None:
    """Make `tree` match `copy`, or raise RefusedError and leave `tree` as it was.

    The limits apply to what the copy holds beyond the tree it was staged from. Paths
    `discard` matches are in neither: they are not counted, checked or merged.
    """
    prepare(copy)
    before = _entries(tree, skip_git=True, discard=discard)
    budget = Budget("the copy", limits, len(before), _size(before))
    after = _entries(copy, skip_git=False, budget=budget, discard=discard)
    _check(tree, copy, before, after)
    for relative, info in after.items():
        old = before.get(relative)
        replaces = old is not None and stat.S_ISDIR(old.st_mode) and not stat.S_ISDIR(info.st_mode)
        if replaces and _holds_discarded(tree, relative, discard):
            raise _refuse(relative, "replaces a directory that holds paths the sandbox discards")
    _delete(tree, set(before) - set(after))
    for relative in sorted(after, key=_depth):
        info = after[relative]
        target = tree / relative
        old = before.get(relative)
        is_dir = stat.S_ISDIR(info.st_mode)
        if old is not None and stat.S_ISDIR(old.st_mode) != is_dir:
            _remove(target)
        if is_dir:
            target.mkdir(exist_ok=True)
        elif stat.S_ISLNK(info.st_mode):
            continue
        elif not target.exists() or not _same(copy / relative, target):
            _remove(target)
            shutil.copyfile(copy / relative, target)
            target.chmod(0o755 if info.st_mode & 0o111 else 0o644)


def check_output(out: Path, limits: Limits) -> None:
    """The directory a sandbox wrote results into holds only directories and plain files."""
    prepare(out)
    found = _entries(out, skip_git=False, budget=Budget("out", limits))
    for relative, info in found.items():
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink > 1:
                raise _refuse(f"out/{relative}", "is a hard link")
        elif not stat.S_ISDIR(info.st_mode):
            raise _refuse(f"out/{relative}", "is not a regular file or directory")
