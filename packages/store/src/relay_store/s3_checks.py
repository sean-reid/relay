"""Reads back an upload's files and checks them against its index."""

import hashlib
import io

from relay_domain.bundle import (
    ACCEPTANCE_FILE,
    BRIEF_FILE,
    CONTEXT_FILE,
    DECISIONS_FILE,
    RUN_FILE,
    SOURCE_FILE,
    BundleFile,
    BundleIndex,
)
from relay_store.errors import UploadError
from relay_store.s3_errors import ObjectMissingError
from relay_store.s3_objects import S3Objects

_CAPTURE = 1 << 20
_CAPTURED = {RUN_FILE, DECISIONS_FILE, SOURCE_FILE, ACCEPTANCE_FILE, CONTEXT_FILE, BRIEF_FILE}


class _Held(io.BytesIO):
    """A sink that keeps at most the declared size, however much the object holds."""

    def __init__(self, limit: int) -> None:
        super().__init__()
        self._limit = limit

    def write(self, data: "bytes | memoryview") -> int:  # type: ignore[override]
        room = self._limit - self.tell()
        if room > 0:
            super().write(bytes(data[:room]))
        return len(data)


def file_problems(
    objects: S3Objects, index: BundleIndex, files: str
) -> tuple[list[str], dict[str, str], dict[str, bytes]]:
    """What is wrong with the stored files, the version of each one read, and the contents of the
    files the bundle checks and the submit read, when they are at most 1 MiB."""
    problems: list[str] = []
    versions: dict[str, str] = {}
    captured: dict[str, bytes] = {}

    def check(entry: BundleFile) -> tuple[str | None, str | None, bytes | None]:
        wanted = entry.path in _CAPTURED and entry.size <= _CAPTURE
        sink = _Held(entry.size) if wanted else None
        try:
            size, sha256, version = objects.measure(files + entry.path, sink)
        except ObjectMissingError:
            return f"{entry.path} was not uploaded", None, None
        if (size, sha256) != (entry.size, entry.sha256):
            return f"{entry.path} does not match the bundle index", None, None
        return None, version, sink.getvalue() if sink is not None else None

    for entry, (problem, version, held) in zip(
        index.files, objects.parallel(check, index.files), strict=True
    ):
        if problem is not None:
            problems.append(problem)
            continue
        assert version is not None
        versions[entry.path] = version
        if held is not None:
            captured[entry.path] = held
    listed = {entry.path for entry in index.files}
    stored = {key.removeprefix(files) for key in objects.keys(files)}
    problems += [f"{path} is not in the bundle index" for path in sorted(stored - listed)]
    return problems, versions, captured


def checked(
    objects: S3Objects, index: BundleIndex, files: str, path: str, captured: dict[str, bytes]
) -> bytes:
    """The bytes of a file as they were hashed, or read again and compared when not held."""
    if path in captured:
        return captured[path]
    entry = next(item for item in index.files if item.path == path)
    try:
        data = objects.get(files + path)
    except ObjectMissingError:
        raise UploadError([f"{path} was not uploaded"]) from None
    if (len(data), hashlib.sha256(data).hexdigest()) != (entry.size, entry.sha256):
        raise UploadError([f"{path} changed while it was checked"])
    return data
