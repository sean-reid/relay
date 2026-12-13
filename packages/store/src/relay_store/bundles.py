"""A git bundle of each accepted task's commit, kept so the work outlives the machine that did it.

The file store keeps `runs/<run id>/bundles/<task id>.bundle` under the scratch root. The cloud
store keeps `bundles/<run id>/<task id>.bundle` in the evidence bucket, where a lifecycle rule
on the `bundles/` prefix expires it.
"""

import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from boto3.s3.transfer import TransferConfig

from relay_store.evidence import check_ids
from relay_store.fsio import sync
from relay_store.s3_errors import ObjectMissingError, mapped
from relay_store.s3_objects import S3Objects
from relay_store.s3_uploads import PART, checksum_args
from relay_store.scratch import Scratch
from relay_store.upload_files import measure

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

BUNDLES_DIRECTORY = "bundles"
SUFFIX = ".bundle"
_TRANSFER = TransferConfig(multipart_threshold=PART, multipart_chunksize=PART)
_DEADLINE_SECONDS = 120.0


def bundle_name(task_id: str) -> str:
    """Where a task's bundle sits within its run, as a task record names it."""
    return f"{BUNDLES_DIRECTORY}/{task_id}{SUFFIX}"


class Bundles(Protocol):
    """Where accepted commits are kept."""

    def keep(self, run_id: str, task_id: str, source: Path) -> str:
        """Store the bundle file `source` for the task, replacing an earlier one, and return its
        name for the task record."""

    def fetch(self, run_id: str, task_id: str, target: Path) -> bool:
        """Write the task's bundle to `target`. False when none is kept."""


class FileBundles:
    """Bundles under the scratch root's run directories."""

    def __init__(self, scratch: Scratch) -> None:
        self.scratch = scratch

    def _path(self, run_id: str, task_id: str) -> Path:
        check_ids(run_id, task_id)
        return self.scratch.run_directory(run_id) / bundle_name(task_id)

    def keep(self, run_id: str, task_id: str, source: Path) -> str:
        target = self._path(run_id, task_id)
        _copy(source, target)
        return bundle_name(task_id)

    def fetch(self, run_id: str, task_id: str, target: Path) -> bool:
        kept = self._path(run_id, task_id)
        if not kept.is_file() or kept.is_symlink():
            return False
        _copy(kept, target)
        return True


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, draft = tempfile.mkstemp(dir=target.parent, prefix=".")
    os.close(descriptor)
    try:
        shutil.copyfile(source, draft)
        with open(draft, "rb") as file:
            os.fsync(file.fileno())
        Path(draft).replace(target)
    finally:
        Path(draft).unlink(missing_ok=True)
    sync(target.parent)


class S3Bundles:
    """Bundles in `bucket`."""

    def __init__(
        self, bucket: str, client: "S3Client", deadline: float = _DEADLINE_SECONDS
    ) -> None:
        self.bucket = bucket
        self.client = client
        self._objects = S3Objects(bucket, client, deadline)

    def keep(self, run_id: str, task_id: str, source: Path) -> str:
        check_ids(run_id, task_id)
        size, sha256 = measure(source)
        extra = checksum_args(size, bytes.fromhex(sha256))

        def upload() -> None:
            with mapped():
                self.client.upload_file(
                    str(source),
                    self.bucket,
                    _key(run_id, task_id),
                    ExtraArgs=extra,
                    Config=_TRANSFER,
                )

        with self._objects.bounded():
            self._objects.call(upload)
        return bundle_name(task_id)

    def fetch(self, run_id: str, task_id: str, target: Path) -> bool:
        check_ids(run_id, task_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, draft = tempfile.mkstemp(dir=target.parent, prefix=".")
        os.close(descriptor)
        try:
            with open(draft, "wb") as sink, self._objects.bounded():
                try:
                    self._objects.measure(_key(run_id, task_id), sink)
                except ObjectMissingError:
                    return False
            Path(draft).replace(target)
            return True
        finally:
            Path(draft).unlink(missing_ok=True)


def _key(run_id: str, task_id: str) -> str:
    return f"{BUNDLES_DIRECTORY}/{run_id}/{task_id}{SUFFIX}"
