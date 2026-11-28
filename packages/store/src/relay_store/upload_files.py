"""Checks and syncs of an upload's files on local disk."""

import hashlib
from pathlib import Path

from relay_domain.bundle import BundleIndex
from relay_store.fsio import sync

CHUNK = 1 << 20


def file_problems(index: BundleIndex, files: Path) -> list[str]:
    problems = []
    listed = {entry.path for entry in index.files}
    for entry in index.files:
        path = files / entry.path
        if not path.is_file() or path.is_symlink():
            problems.append(f"{entry.path} was not uploaded")
        elif measure(path) != (entry.size, entry.sha256):
            problems.append(f"{entry.path} does not match the bundle index")
    stored = (path for path in sorted(files.rglob("*")) if not path.is_dir() or path.is_symlink())
    problems += [
        f"{relative} is not in the bundle index"
        for relative in (path.relative_to(files).as_posix() for path in stored)
        if relative not in listed
    ]
    return problems


def measure(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        while chunk := file.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def sync_tree(root: Path) -> None:
    for path in (root, *root.rglob("*")):
        sync(path)
