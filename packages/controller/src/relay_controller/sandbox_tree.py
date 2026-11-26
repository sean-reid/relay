"""Copy a working tree into a sandbox and take the result back without trusting it."""

import contextlib
import filecmp
import os
import shutil
import stat
from collections.abc import Iterable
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


def _entries(root: Path, skip_git: bool) -> dict[str, os.stat_result]:
    found: dict[str, os.stat_result] = {}
    for directory, names, files in os.walk(root, followlinks=False):
        if skip_git:
            names[:] = [name for name in names if name.lower() != GIT]
            files = [name for name in files if name.lower() != GIT]
        for name in (*names, *files):
            path = Path(directory, name)
            found[path.relative_to(root).as_posix()] = path.lstat()
    return found


def _refuse(relative: str, why: str) -> RefusedError:
    return RefusedError(f"{relative} {why}")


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


def merge(tree: Path, copy: Path) -> None:
    """Make `tree` match `copy`, or raise RefusedError and leave `tree` as it was."""
    before = _entries(tree, skip_git=True)
    after = _entries(copy, skip_git=False)
    _check(tree, copy, before, after)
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


def check_output(out: Path) -> None:
    """The directory a sandbox wrote results into holds only directories and plain files."""
    for relative, info in _entries(out, skip_git=False).items():
        if stat.S_ISREG(info.st_mode):
            if info.st_nlink > 1:
                raise _refuse(f"out/{relative}", "is a hard link")
        elif not stat.S_ISDIR(info.st_mode):
            raise _refuse(f"out/{relative}", "is not a regular file or directory")
