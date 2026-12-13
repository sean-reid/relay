"""Write one file into a handoff directory's attachments, whole or not at all."""

import contextlib
import os
import tempfile
from pathlib import Path

from relay_domain.bundle import ATTACHMENTS_DIR


def write_attachment(directory: Path, relative: str, data: bytes) -> Path:
    """`data` as the file `relative` in the bundle's attachments, replaced whole or not at all."""
    folder = directory / ATTACHMENTS_DIR
    target = directory / relative
    if folder.is_symlink() or target.is_symlink():
        raise OSError(f"{ATTACHMENTS_DIR} and {relative} must not be symlinks")
    folder.mkdir(exist_ok=True)
    handle, name = tempfile.mkstemp(prefix=".attachment-", dir=directory)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(name, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name)
    return target
