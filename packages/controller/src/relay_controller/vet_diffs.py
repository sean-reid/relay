"""What the vet commands that try changed code share: files laid over a tree, the diffs they keep
beside the handoff, and text made safe to record."""

import difflib
import os
import shutil
from pathlib import Path

from relay_controller.prove_fakes import Overlay
from relay_domain.bundle import INDEX_FILE
from relay_domain.vetting import MAX_DETAIL_CHARS

MAX_FILE_BYTES = 1 << 20
MAX_DIFF_BYTES = 200 << 10
MAX_DIFF_NAME = 500

Files = dict[str, tuple[bytes | None, str]]


def flat(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    """`text` on one line with no control characters, cut to `limit`."""
    clean = "".join(char if char.isprintable() or char.isspace() else " " for char in text)
    return " ".join(clean.split())[:limit]


def _parts(path: str) -> tuple[str, ...]:
    parts = Path(path).parts
    if (
        not parts
        or ".." in parts
        or ".git" in {p.lower() for p in parts}
        or Path(path).is_absolute()
    ):
        raise ValueError(f"{path} is not a path a tree may hold")
    return parts


def _directory(tree: Path, parts: tuple[str, ...], make: bool) -> Path | None:
    """The directory holding the last part, made of real directories: a link or a file in the
    way is replaced when `make` is set, and otherwise ends the search with None."""
    found = tree
    for part in parts[:-1]:
        found = found / part
        if found.is_symlink() or (found.exists() and not found.is_dir()):
            if not make:
                return None
            found.unlink()
        if make:
            found.mkdir(exist_ok=True)
        elif not found.is_dir():
            return None
    return found


def lay_files(files: Files) -> Overlay:
    """An overlay that writes each file, or removes it when its bytes are None. It never follows a
    link, and a path with a `..` or `.git` part is refused with ValueError."""

    def lay(tree: Path) -> None:
        for path, (data, mode) in files.items():
            parts = _parts(path)
            directory = _directory(tree, parts, data is not None)
            if directory is None:
                continue
            target = directory / parts[-1]
            if data is None:
                if not target.is_dir() or target.is_symlink():
                    target.unlink(missing_ok=True)
                continue
            if target.is_symlink() or target.is_file():
                target.unlink()
            descriptor = os.open(
                target,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o755 if mode == "100755" else 0o644,
            )
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
            target.chmod(0o755 if mode == "100755" else 0o644)

    return lay


def text_lines(data: bytes | None) -> list[str]:
    return (data or b"").decode("utf-8", errors="replace").splitlines(keepends=True)


def unified(path: str, before: bytes | None, after: bytes | None) -> list[str]:
    """The lines of the diff of one file."""
    return list(
        difflib.unified_diff(text_lines(before), text_lines(after), f"a/{path}", f"b/{path}")
    )


def usable(root: Path, task_id: str) -> bool:
    """Whether the task's diffs may be written or removed under `root`: no part of the path is a
    link, each is a directory when it exists, and `root` is not a handoff."""
    for path in (root, root / task_id):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            return False
    return not (root / INDEX_FILE).exists()


def discard(root: Path, task_id: str) -> None:
    """Remove the diffs kept for the task."""
    if usable(root, task_id):
        shutil.rmtree(root / task_id, ignore_errors=True)


class DiffStore:
    """The diffs kept for each task under `root`, which is beside a handoff and never in it."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def _directory(self, task_id: str) -> Path | None:
        """The directory the task's diffs go in, made when it is safe to write there."""
        if not usable(self._root, task_id):
            return None
        try:
            (self._root / task_id).mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        return self._root / task_id

    def clear(self, task_id: str) -> None:
        """Remove the diffs an earlier run left for the task."""
        found = self._root / task_id
        if usable(self._root, task_id) and found.is_dir():
            for path in found.glob("*.diff"):
                if path.is_file() and not path.is_symlink():
                    path.unlink(missing_ok=True)

    def keep(self, task_id: str, label: str, text: str) -> str | None:
        """Write the diff, never through a link, and name it relative to the handoff's parent."""
        found = self._directory(task_id)
        if found is None:
            return None
        path = found / f"{label}.diff"
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text[:MAX_DIFF_BYTES])
        except OSError:
            return None
        named = f"{self._root.name}/{task_id}/{label}.diff"
        return named if len(named) <= MAX_DIFF_NAME else None
