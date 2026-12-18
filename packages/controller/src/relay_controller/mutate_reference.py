"""The reference solution of a handoff: the files of a directory that some task may write."""

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from relay_controller.held_out import held_paths
from relay_controller.prove_handoff import Handoff
from relay_controller.vet_diffs import MAX_FILE_BYTES, Files
from relay_domain.identifiers import glob_covers, is_reserved, may_write
from relay_domain.manifest import TaskKind

MAX_FILES = 5000


class UnreadableReferenceError(Exception):
    """The reference directory cannot be read as a solution."""


@dataclass(frozen=True)
class Reference:
    """The files taken, by path, and how many files of the directory were left out."""

    files: Files
    left_out: int
    path: str = ""

    @property
    def digest(self) -> str:
        """A hash of the taken files' paths, modes and bytes."""
        digest = hashlib.sha256()
        for path in sorted(self.files):
            data, mode = self.files[path]
            digest.update(f"{path}\0{mode}\0{hashlib.sha256(data or b'').hexdigest()}\n".encode())
        return digest.hexdigest()


def _walk(root: Path) -> list[Path]:
    found: list[Path] = []
    for directory, names, files in os.walk(root, followlinks=False):
        names[:] = sorted(name for name in names if name != ".git")
        found += [Path(directory, name) for name in sorted(files)]
        if len(found) > MAX_FILES:
            raise UnreadableReferenceError(f"{root} holds more than {MAX_FILES} files")
    return found


def read_reference(
    root: Path, handoff: Handoff, kinds: frozenset[TaskKind] = frozenset({TaskKind.CODE})
) -> Reference:
    """The files of `root` that some task of one of `kinds` may write: not reserved, not protected by a
    check, and not held out. A link or a file over the size limit is left out; a `root` that is
    not a plain directory raises UnreadableReferenceError."""
    if root.is_symlink() or not root.is_dir():
        raise UnreadableReferenceError(f"{root} is not a directory")
    tasks = [item for item in handoff.manifest.tasks if item.kind in kinds]
    protected = [pattern for item in handoff.acceptance.checks for pattern in item.protected_paths]
    taken: Files = {}
    left_out = 0
    for path in _walk(root):
        name = path.relative_to(root).as_posix()
        status = path.lstat()
        allowed = (
            stat.S_ISREG(status.st_mode)
            and status.st_size <= MAX_FILE_BYTES
            and any(may_write(task.writable_paths, name) for task in tasks)
            and not is_reserved(name)
            and not any(glob_covers(pattern, name) for pattern in protected)
            and not held_paths(handoff.held_out, name)
        )
        if not allowed:
            left_out += 1
            continue
        executable = status.st_mode & stat.S_IXUSR
        taken[name] = (path.read_bytes(), "100755" if executable else "100644")
    return Reference(taken, left_out, str(root.resolve()))
