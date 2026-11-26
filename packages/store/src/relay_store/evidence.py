"""The evidence files a worker leaves under a run directory, read as data that may be damaged."""

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from relay_domain.loading import load_json
from relay_store.local import LocalStore

EVIDENCE_DIRECTORY = "evidence"
MAX_EVIDENCE_BYTES = 1 << 20


def read_evidence(directory: Path) -> Iterator[tuple[Path, dict[str, Any] | None]]:
    """Each `*.json` under `directory` with its JSON object, or None when it cannot be used.

    Only a regular file within the size cap is opened, never through a link and never in a way
    that can wait on a writer, so a fifo or a directory with that name cannot stall the reader.
    Any other entry that is not a regular file or a directory, such as a fifo or a link, is
    reported with None as well: it holds nothing that can be trusted.
    """
    try:
        paths = sorted(directory.rglob("*"))
    except OSError:
        return
    for path in paths:
        if path.suffix == ".json":
            yield path, _read(path)
        elif _unusual(path):
            yield path, None


def _unusual(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except OSError:
        return True
    return not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))


def store_evidence(store: LocalStore) -> Iterator[tuple[str, Path, dict[str, Any] | None]]:
    """Every run's evidence in the store, with the id of the run whose directory holds it."""
    runs = store.root / "runs"
    try:
        directories = sorted(path for path in runs.iterdir() if path.is_dir())
    except OSError:
        return
    for run in directories:
        for path, data in read_evidence(run / EVIDENCE_DIRECTORY):
            yield run.name, path, data


def _read(path: Path) -> dict[str, Any] | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_EVIDENCE_BYTES:
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            data = load_json(handle.read(MAX_EVIDENCE_BYTES + 1).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    finally:
        os.close(descriptor)
    return data if isinstance(data, dict) else None
