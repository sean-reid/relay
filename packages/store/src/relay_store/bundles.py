"""A git bundle of each accepted task's commit and of each rejected attempt's, kept so the work
outlives the machine that did it.

The file store keeps `runs/<run id>/bundles/<task id>.bundle` and
`runs/<run id>/bundles/attempts/<attempt id>.bundle` under the scratch root. The cloud store keeps
`bundles/<run id>/<task id>.bundle` and `bundles/<run id>/attempts/<attempt id>.bundle` in the
evidence bucket, where a lifecycle rule on the `bundles/` prefix expires them.
"""

import io
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from boto3.exceptions import S3UploadFailedError
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError

from relay_domain.identifiers import SLUG_PATTERN
from relay_domain.tasks import KeptBundle
from relay_store.errors import StoreError
from relay_store.evidence import ATTEMPT_ID, TASK_ID, check_ids
from relay_store.fsio import replace as replace_file
from relay_store.fsio import sync
from relay_store.s3_errors import ObjectMissingError
from relay_store.s3_objects import S3Objects
from relay_store.s3_uploads import PART, checksum_args
from relay_store.scratch import Scratch
from relay_store.upload_files import measure

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

BUNDLES_DIRECTORY = "bundles"
SUFFIX = ".bundle"
LOG_SUFFIX = ".log"
HELD_FILE = "held-out.json"
# A Lambda response holds 6 MB once base64 encoded, which is 4/3 of the bytes.
MAX_ATTEMPT_BUNDLE_BYTES = 4 << 20
MAX_LOG_BYTES = 1 << 20
_TRANSFER = TransferConfig(multipart_threshold=PART, multipart_chunksize=PART)
_DEADLINE_SECONDS = 120.0
ATTEMPTS_DIRECTORY = "attempts"
SLUG = re.compile(SLUG_PATTERN)
_NAME = re.compile(
    f"{BUNDLES_DIRECTORY}/((?P<task>{TASK_ID.pattern})"
    f"|{ATTEMPTS_DIRECTORY}/(?P<attempt>{ATTEMPT_ID.pattern})){re.escape(SUFFIX)}"
)


def bundle_name(task_id: str) -> str:
    """Where a task's bundle sits within its run, as a task record names it."""
    return f"{BUNDLES_DIRECTORY}/{task_id}{SUFFIX}"


def attempt_bundle_name(attempt_id: str) -> str:
    """Where a rejected attempt's bundle sits within its run, as its attempt record names it."""
    return f"{BUNDLES_DIRECTORY}/{ATTEMPTS_DIRECTORY}/{attempt_id}{SUFFIX}"


class BundleDamagedError(StoreError):
    """The stored bytes are not the ones that were kept."""


class Bundles(Protocol):
    """Where accepted and rejected commits are kept."""

    def keep(self, run_id: str, task_id: str, source: Path) -> KeptBundle:
        """Store the bundle file `source` for the task, replacing an earlier one, and return
        what the task record keeps to find and check it."""

    def keep_attempt(self, run_id: str, attempt_id: str, source: Path) -> KeptBundle:
        """Store the bundle file `source` for the attempt, replacing an earlier one, and return
        what the attempt record keeps to find and check it."""

    def fetch(self, run_id: str, kept: KeptBundle, target: Path) -> bool:
        """Write the bundle `kept` names to `target`. False when none is stored; a StoreError
        when the stored bytes are not the size and SHA-256 recorded."""

    def keep_log(self, run_id: str, attempt_id: str, check_id: str, data: bytes) -> None:
        """Store the log of a check of the attempt, replacing an earlier one. At most
        MAX_LOG_BYTES."""

    def fetch_log(self, run_id: str, attempt_id: str, check_id: str) -> bytes | None:
        """The stored log of a check of the attempt, or None when there is none."""

    def keep_held(self, run_id: str, attempt_id: str, data: bytes) -> None:
        """Store what the owner may see of the attempt's failed held-out checks, replacing an
        earlier copy. At most MAX_LOG_BYTES."""

    def fetch_held(self, run_id: str, attempt_id: str) -> bytes | None:
        """What `keep_held` stored for the attempt, or None when there is nothing."""


def log_name(attempt_id: str, check_id: str) -> str:
    """Where a check's log sits within its run."""
    return f"{BUNDLES_DIRECTORY}/{ATTEMPTS_DIRECTORY}/{attempt_id}/{check_id}{LOG_SUFFIX}"


def held_name(attempt_id: str) -> str:
    """Where the owner-only held-out detail of an attempt sits within its run."""
    return f"{BUNDLES_DIRECTORY}/{ATTEMPTS_DIRECTORY}/{attempt_id}/{HELD_FILE}"


def _check_held(run_id: str, attempt_id: str, data: bytes | None = None) -> None:
    check_ids(run_id, attempt_id=attempt_id)
    if data is not None and len(data) > MAX_LOG_BYTES:
        raise StoreError(f"held-out detail is {len(data)} bytes; the limit is {MAX_LOG_BYTES}")


def _check_log(run_id: str, attempt_id: str, check_id: str, data: bytes | None = None) -> None:
    check_ids(run_id, attempt_id=attempt_id)
    if not SLUG.fullmatch(check_id):
        raise StoreError(f"{check_id[:80]!r} is not a check id")
    if data is not None and len(data) > MAX_LOG_BYTES:
        raise StoreError(f"a log is {len(data)} bytes; the limit is {MAX_LOG_BYTES}")


def _check_name(run_id: str, kept: KeptBundle) -> None:
    found = _NAME.fullmatch(kept.name)
    if found is None:
        raise StoreError(f"{kept.name[:80]!r} is not a bundle name")
    check_ids(run_id, found["task"], found["attempt"])


class FileBundles:
    """Bundles under the scratch root's run directories."""

    def __init__(self, scratch: Scratch) -> None:
        self.scratch = scratch

    def keep(self, run_id: str, task_id: str, source: Path) -> KeptBundle:
        check_ids(run_id, task_id)
        return self._keep(run_id, bundle_name(task_id), source)

    def keep_attempt(self, run_id: str, attempt_id: str, source: Path) -> KeptBundle:
        check_ids(run_id, attempt_id=attempt_id)
        return self._keep(run_id, attempt_bundle_name(attempt_id), source)

    def _keep(self, run_id: str, name: str, source: Path) -> KeptBundle:
        size, sha256 = measure(source)
        _copy(source, self.scratch.run_directory(run_id) / name)
        return KeptBundle(name=name, size=size, sha256=sha256)

    def fetch(self, run_id: str, kept: KeptBundle, target: Path) -> bool:
        _check_name(run_id, kept)
        stored = self.scratch.run_directory(run_id) / kept.name
        if not stored.is_file() or stored.is_symlink():
            return False
        _copy(stored, target, kept)
        return True

    def keep_log(self, run_id: str, attempt_id: str, check_id: str, data: bytes) -> None:
        _check_log(run_id, attempt_id, check_id, data)
        target = self.scratch.run_directory(run_id) / log_name(attempt_id, check_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        replace_file(target, data)

    def fetch_log(self, run_id: str, attempt_id: str, check_id: str) -> bytes | None:
        _check_log(run_id, attempt_id, check_id)
        stored = self.scratch.run_directory(run_id) / log_name(attempt_id, check_id)
        if not stored.is_file() or stored.is_symlink():
            return None
        return stored.read_bytes()[:MAX_LOG_BYTES]

    def keep_held(self, run_id: str, attempt_id: str, data: bytes) -> None:
        _check_held(run_id, attempt_id, data)
        target = self.scratch.run_directory(run_id) / held_name(attempt_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        replace_file(target, data)

    def fetch_held(self, run_id: str, attempt_id: str) -> bytes | None:
        _check_held(run_id, attempt_id)
        stored = self.scratch.run_directory(run_id) / held_name(attempt_id)
        if not stored.is_file() or stored.is_symlink():
            return None
        return stored.read_bytes()[:MAX_LOG_BYTES]


def _copy(source: Path, target: Path, expect: KeptBundle | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, draft = tempfile.mkstemp(dir=target.parent, prefix=".")
    os.close(descriptor)
    try:
        shutil.copyfile(source, draft)
        if expect is not None:
            _require(Path(draft), expect)
        with open(draft, "rb") as file:
            os.fsync(file.fileno())
        Path(draft).replace(target)
    finally:
        Path(draft).unlink(missing_ok=True)
    sync(target.parent)


def _require(path: Path, kept: KeptBundle) -> None:
    if measure(path) != (kept.size, kept.sha256):
        raise BundleDamagedError(f"{kept.name} is not the size and SHA-256 that were kept")


class S3Bundles:
    """Bundles in `bucket`."""

    def __init__(
        self, bucket: str, client: "S3Client", deadline: float = _DEADLINE_SECONDS
    ) -> None:
        self.bucket = bucket
        self.client = client
        self._objects = S3Objects(bucket, client, deadline)

    def keep(self, run_id: str, task_id: str, source: Path) -> KeptBundle:
        check_ids(run_id, task_id)
        return self._keep(run_id, bundle_name(task_id), source)

    def keep_attempt(self, run_id: str, attempt_id: str, source: Path) -> KeptBundle:
        check_ids(run_id, attempt_id=attempt_id)
        return self._keep(run_id, attempt_bundle_name(attempt_id), source)

    def _keep(self, run_id: str, name: str, source: Path) -> KeptBundle:
        size, sha256 = measure(source)
        extra = checksum_args(size, bytes.fromhex(sha256))

        def upload() -> None:
            try:
                self.client.upload_file(
                    str(source),
                    self.bucket,
                    _key(run_id, name),
                    ExtraArgs=extra,
                    Config=_TRANSFER,
                )
            except S3UploadFailedError as error:
                if isinstance(error.__context__, ClientError):
                    raise error.__context__ from None
                raise

        with self._objects.bounded():
            self._objects.call(upload)
        return KeptBundle(name=name, size=size, sha256=sha256)

    def fetch(self, run_id: str, kept: KeptBundle, target: Path) -> bool:
        _check_name(run_id, kept)
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, draft = tempfile.mkstemp(dir=target.parent, prefix=".")
        os.close(descriptor)
        try:
            with open(draft, "wb") as sink, self._objects.bounded():
                try:
                    size, sha256, _ = self._objects.measure(_key(run_id, kept.name), sink)
                except ObjectMissingError:
                    return False
            if (size, sha256) != (kept.size, kept.sha256):
                raise BundleDamagedError(f"{kept.name} is not the size and SHA-256 that were kept")
            Path(draft).replace(target)
            return True
        finally:
            Path(draft).unlink(missing_ok=True)

    def keep_log(self, run_id: str, attempt_id: str, check_id: str, data: bytes) -> None:
        _check_log(run_id, attempt_id, check_id, data)
        with self._objects.bounded():
            self._objects.put(_key(run_id, log_name(attempt_id, check_id)), data)

    def fetch_log(self, run_id: str, attempt_id: str, check_id: str) -> bytes | None:
        _check_log(run_id, attempt_id, check_id)
        sink = io.BytesIO()
        with self._objects.bounded():
            try:
                self._objects.measure(_key(run_id, log_name(attempt_id, check_id)), sink)
            except ObjectMissingError:
                return None
        return sink.getvalue()[:MAX_LOG_BYTES]

    def keep_held(self, run_id: str, attempt_id: str, data: bytes) -> None:
        _check_held(run_id, attempt_id, data)
        with self._objects.bounded():
            self._objects.put(_key(run_id, held_name(attempt_id)), data)

    def fetch_held(self, run_id: str, attempt_id: str) -> bytes | None:
        _check_held(run_id, attempt_id)
        sink = io.BytesIO()
        with self._objects.bounded():
            try:
                self._objects.measure(_key(run_id, held_name(attempt_id)), sink)
            except ObjectMissingError:
                return None
        return sink.getvalue()[:MAX_LOG_BYTES]


def _key(run_id: str, name: str) -> str:
    return f"{BUNDLES_DIRECTORY}/{run_id}/{name.removeprefix(f'{BUNDLES_DIRECTORY}/')}"
