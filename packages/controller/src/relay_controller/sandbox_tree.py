"""Copy a working tree into a sandbox and take the result back without trusting it."""

import contextlib
import filecmp
import os
import shutil
import stat
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

GIT = ".git"


class RefusedError(Exception):
    """What came out of a sandbox is not something a tree may hold: the candidate is at fault."""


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


def _raise(error: OSError) -> None:
    raise _unreadable(error)


def _entries(
    root: Path, skip_git: bool, onerror: Callable[[OSError], None] | None = None
) -> dict[str, os.stat_result]:
    found: dict[str, os.stat_result] = {}
    for directory, names, files in os.walk(root, followlinks=False, onerror=onerror):
        if skip_git:
            names[:] = [name for name in names if name.lower() != GIT]
            files = [name for name in files if name.lower() != GIT]
        for name in (*names, *files):
            path = Path(directory, name)
            found[path.relative_to(root).as_posix()] = path.lstat()
    return found


def _refuse(relative: str, why: str) -> RefusedError:
    return RefusedError(f"{relative} {why}")


def _bounded(found: dict[str, os.stat_result], limits: Limits, name: str) -> None:
    if len(found) > limits.max_entries:
        raise _refuse(
            name, f"holds {len(found)} entries, more than the {limits.max_entries} allowed"
        )
    size = sum(info.st_size for info in found.values() if stat.S_ISREG(info.st_mode))
    if size > limits.max_bytes:
        raise _refuse(name, f"holds {size} bytes, more than the {limits.max_bytes} allowed")


def _check(
    tree: Path,
    copy: Path,
    before: dict[str, os.stat_result],
    after: dict[str, os.stat_result],
    limits: Limits,
) -> None:
    _bounded(after, limits, "the copy")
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


def merge(tree: Path, copy: Path, limits: Limits) -> None:
    """Make `tree` match `copy`, or raise RefusedError and leave `tree` as it was."""
    try:
        open_up(copy)
    except OSError as error:
        raise _unreadable(error) from error
    before = _entries(tree, skip_git=True)
    after = _entries(copy, skip_git=False, onerror=_raise)
    _check(tree, copy, before, after, limits)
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
    found = _entries(out, skip_git=False, onerror=_raise)
    _bounded(found, limits, "out")
    for relative, info in found.items():
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink > 1:
                raise _refuse(f"out/{relative}", "is a hard link")
        elif not stat.S_ISDIR(info.st_mode):
            raise _refuse(f"out/{relative}", "is not a regular file or directory")
