"""Durable file writes: every write is flushed, and replacing a file is atomic."""

import contextlib
import json
import os
from pathlib import Path
from uuid import uuid4

from relay_domain.base import Contract


def dump(model: Contract) -> bytes:
    return (json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True) + "\n").encode()


def write(path: Path, data: bytes) -> None:
    with path.open("wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def replace(path: Path, data: bytes) -> None:
    draft = path.with_name(f".{uuid4().hex}")
    write(draft, data)
    draft.replace(path)
    sync(path.parent)


def sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        # Some filesystems refuse to sync a directory; the files in it are synced already.
        with contextlib.suppress(OSError):
            os.fsync(descriptor)
    finally:
        os.close(descriptor)
