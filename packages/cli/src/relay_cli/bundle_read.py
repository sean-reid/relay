"""Read a prepared handoff directory once, through no symlink, and check it against its index."""

import hashlib
import os
import stat
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from relay_domain.bundle import INDEX_FILE, BundleIndex, content_hash

KEEP_BYTES = 4 << 20


def plain(directory: Path, relative: str) -> Path:
    """`relative` inside `directory`, reached through no symlink."""
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"{relative} is not a path inside the handoff")
    found = directory
    for part in path.parts:
        found = found / part
        try:
            mode = found.lstat().st_mode
        except OSError as error:
            raise ValueError(f"{relative} is missing") from error
        if stat.S_ISLNK(mode):
            raise ValueError(f"{relative} goes through a symlink")
    if not stat.S_ISREG(mode):
        raise ValueError(f"{relative} is not a regular file")
    return found


def open_plain(directory: Path, relative: str) -> BinaryIO:
    """The listed file, opened through no symlink, for the bytes that were verified."""
    descriptor = os.open(plain(directory, relative), os.O_RDONLY | os.O_NOFOLLOW)
    return os.fdopen(descriptor, "rb")


def removed(error: ValueError) -> bool:
    """Whether `plain` refused because the file is gone, rather than reached through a symlink."""
    return str(error).endswith("is missing")


def read_once(path: Path) -> tuple[str, int, bytes | None]:
    """Hash and size of the file, and its bytes when small enough to be parsed."""
    digest = hashlib.sha256()
    kept = bytearray()
    size = 0
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
            if size <= KEEP_BYTES:
                kept += chunk
    return digest.hexdigest(), size, bytes(kept) if size <= KEEP_BYTES else None


def verify(directory: Path, index: BundleIndex) -> tuple[dict[str, bytes], list[str]]:
    """Read every listed file once and compare what was read with the index."""
    kept: dict[str, bytes] = {}
    reasons = []
    if content_hash(index.files) != index.content_sha256:
        reasons.append(f"{INDEX_FILE} does not match its own file list")
    for entry in index.files:
        try:
            digest, size, data = read_once(plain(directory, entry.path))
        except ValueError as error:
            reasons.append(str(error))
        except OSError as error:
            reasons.append(f"{entry.path}: {error.strerror or error}")
        else:
            if digest != entry.sha256 or size != entry.size:
                reasons.append(f"{entry.path} changed since prepare")
            elif data is not None:
                kept[entry.path] = data
    return kept, reasons


def read_text(path: Path) -> str:
    _, _, data = read_once(plain(path.parent, path.name))
    if data is None:
        raise ValueError("too large")
    return data.decode("utf-8")
