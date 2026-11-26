"""The evidence files a worker leaves under a run directory, read as data that may be damaged."""

import os
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from relay_domain.loading import load_json
from relay_store.scratch import Scratch

EVIDENCE_DIRECTORY = "evidence"
MAX_EVIDENCE_BYTES = 1 << 20

Found = tuple[Path, dict[str, Any] | None]


def read_evidence(directory: Path) -> Iterator[Found]:
    """Each `*.json` under `directory` with its JSON object, or None when it cannot be used.

    A directory that does not exist holds nothing. Anything that cannot be listed or read is
    reported with None, so a caller can tell that spend may be missing: a directory that cannot
    be listed, a `*.json` that is not a regular file within the size cap, and any other entry
    that is not a regular file or a directory, such as a fifo or a link. A regular file is
    opened without following links and without waiting on a writer.
    """
    try:
        with os.scandir(directory) as scan:
            entries = sorted(scan, key=lambda entry: entry.name)
    except FileNotFoundError:
        return
    except OSError:
        yield directory, None
        return
    for entry in entries:
        path = Path(entry.path)
        try:
            regular = entry.is_file(follow_symlinks=False)
            plain_directory = entry.is_dir(follow_symlinks=False)
        except OSError:
            yield path, None
            continue
        if path.suffix == ".json":
            yield path, _read(path) if regular else None
        elif plain_directory:
            yield from read_evidence(path)
        elif not regular:
            yield path, None


def store_evidence(scratch: Scratch) -> Iterator[tuple[str, Path, dict[str, Any] | None]]:
    """Every run's evidence under the scratch root, with the id of the run whose directory holds it."""
    runs = scratch.runs
    try:
        with os.scandir(runs) as scan:
            directories = sorted(
                (entry for entry in scan if entry.is_dir(follow_symlinks=False)),
                key=lambda entry: entry.name,
            )
    except FileNotFoundError:
        return
    except OSError:
        yield "", runs, None
        return
    for run in directories:
        for path, data in read_evidence(Path(run.path) / EVIDENCE_DIRECTORY):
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
