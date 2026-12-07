"""Bundle inputs in an S3 bucket, with the input operations of LocalStore.

Layout in the bucket:

    uploads/<upload id>/      bundle.json and files/ of an upload in progress
    inputs/<content sha256>/  files/, manifest.json, and bundle.json, which is written last
"""

import hashlib
import logging
import os
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO
from uuid import uuid4

from boto3.s3.transfer import TransferConfig

from relay_domain.bundle import (
    BRIEF_FILE,
    INDEX_FILE,
    BundleFile,
    BundleIndex,
)
from relay_domain.hashing import canonical_json, manifest_hash
from relay_domain.manifest import RunManifest
from relay_store.errors import (
    DamagedManifestError,
    StoreError,
    UnknownInputsError,
    UnknownUploadError,
    UploadError,
)
from relay_store.fsio import dump
from relay_store.loading import load_record
from relay_store.local import (
    FILES_DIR,
    LEFTOVER_SECONDS,
    MANIFEST_FILE,
    UPLOAD_ID,
)
from relay_store.presign import Presigned, presign_put
from relay_store.s3_checks import checked, file_problems
from relay_store.s3_errors import (
    ObjectMissingError,
    PreconditionError,
    mapped,
)
from relay_store.s3_objects import S3Objects
from relay_store.s3_uploads import (
    PART,
    SWEEP_INTERVAL,
    Kept,
    b64,
    cache_path,
    checksum_args,
    inputs_prefix,
    parse_index,
    require_hash,
    require_same,
    stale_keys,
    upload_prefix,
)
from relay_store.upload_files import CHUNK, measure
from relay_store.verify import input_problems

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

_TRANSFER = TransferConfig(multipart_threshold=PART, multipart_chunksize=PART)
_DEADLINE_SECONDS = 120.0
_LOG = logging.getLogger(__name__)


def _now() -> float:
    return time.time()


def _bounded[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """Give a public operation its deadline. A call made from inside one shares it."""

    @wraps(method)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        owner = args[0]
        assert isinstance(owner, S3Inputs)
        with owner._objects.bounded():
            return method(*args, **kwargs)

    return run


class S3Inputs:
    """Inputs are complete if and only if inputs/<content sha256>/bundle.json exists.

    The role that writes here can write under inputs/, so reads always verify: every object
    is checked against the index, and a revision with a damaged file is repaired by finalizing
    the same content again. Files copied for a revision whose marker was never written stay as
    unreachable objects until that content is finalized.

    Each public operation has `deadline` seconds in all. The client should be built with short
    timeouts and few retries, for example Config(connect_timeout=2, read_timeout=10,
    retries={"max_attempts": 2, "mode": "standard"}), since this class retries on top of them.

    Files read for the controller are verified and kept under `cache`. The cache directory
    must be private to the process, and nothing in it is ever evicted.
    """

    def __init__(
        self,
        bucket: str,
        client: "S3Client",
        cache: Path,
        deadline: float = _DEADLINE_SECONDS,
    ) -> None:
        self.bucket = bucket
        self.client = client
        self.cache = cache
        self.deadline = deadline
        self._objects = S3Objects(bucket, client, deadline)
        self._swept: float | None = None
        self._kept = 0
        self._verified: OrderedDict[tuple[str, str], BundleIndex | RunManifest] = OrderedDict()
        self._lock = threading.Lock()

    def keep_verified(self, limit: int) -> None:
        """Remember up to `limit` verified indexes and manifests, by content hash. Both are
        immutable values, so a later read of the same revision is not made again."""
        self._kept = limit

    def _remembered[T: BundleIndex | RunManifest](
        self, kind: str, content_sha256: str, read: Callable[[], T]
    ) -> T:
        if not self._kept:
            return read()
        key = (kind, content_sha256)
        with self._lock:
            held = self._verified.get(key)
            if held is not None:
                self._verified.move_to_end(key)
                return held  # type: ignore[return-value]
        value = read()
        with self._lock:
            self._verified[key] = value
            while len(self._verified) > self._kept:
                self._verified.popitem(last=False)
        return value

    @_bounded
    def open_upload(self, index: BundleIndex) -> str:
        """Declare the files about to be uploaded. Returns the upload's id."""
        upload_id = uuid4().hex
        self._sweep()
        self._objects.put(upload_prefix(upload_id) + INDEX_FILE, dump(index))
        return upload_id

    @_bounded
    def put(self, upload_id: str, path: str, source: BinaryIO) -> None:
        """Store one declared file, refusing bytes that differ from what was declared."""
        index = self._upload_index(upload_id)
        entry = next((item for item in index.files if item.path == path), None)
        if entry is None:
            raise UploadError([f"{path} is not in the bundle index"])
        digest = hashlib.sha256()
        size = 0
        with tempfile.SpooledTemporaryFile(max_size=PART) as spool:
            while chunk := source.read(CHUNK):
                digest.update(chunk)
                size += len(chunk)
                spool.write(chunk)
            if (size, digest.hexdigest()) != (entry.size, entry.sha256):
                raise UploadError([f"{path} does not match the bundle index"])
            spool.seek(0)
            with mapped():
                self.client.upload_fileobj(
                    spool,
                    self.bucket,
                    upload_prefix(upload_id) + f"{FILES_DIR}/{path}",
                    ExtraArgs=checksum_args(size, digest.digest()),
                    Config=_TRANSFER,
                )

    @_bounded
    def declared(self, upload_id: str) -> BundleIndex:
        """The index an open upload was declared with."""
        return self._upload_index(upload_id)

    @_bounded
    def presign_put(self, upload_id: str, path: str, expires_seconds: int) -> Presigned:
        """A URL that stores one declared file, and only those bytes, for `expires_seconds`."""
        return self.presign_many(upload_id, [path], expires_seconds)[0]

    @_bounded
    def presign_many(
        self, upload_id: str, paths: list[str], expires_seconds: int
    ) -> list[Presigned]:
        """`presign_put` for each path, reading the upload's index once."""
        entries = {entry.path: entry for entry in self._upload_index(upload_id).files}
        missing = [f"{path} is not in the bundle index" for path in paths if path not in entries]
        if missing:
            raise UploadError(missing)
        with mapped():
            return [
                presign_put(
                    self.client,
                    self.bucket,
                    upload_prefix(upload_id) + f"{FILES_DIR}/{path}",
                    entries[path],
                    expires_seconds,
                )
                for path in paths
            ]

    @_bounded
    def abandon(self, upload_id: str) -> None:
        """Drop an upload. One that was already kept or dropped is left alone."""
        if UPLOAD_ID.fullmatch(upload_id):
            self._objects.delete(self._objects.keys(upload_prefix(upload_id)))

    @_bounded
    def finalize(self, upload_id: str, keep: bool = False) -> BundleIndex:
        """Verify the upload against its index and keep it under its content hash.

        A rejected upload is dropped. An accepted one is dropped too unless `keep` is set, in
        which case it stays until `abandon`, so a caller that fails after this can finalize again.
        """
        return self.accept(upload_id, keep).index

    @_bounded
    def accept(
        self, upload_id: str, keep: bool = False, declared: BundleIndex | None = None
    ) -> Kept:
        """`finalize`, returning what was verified. `declared` is the index `declared` returned
        for this upload, which saves reading it again."""
        index = self._upload_index(upload_id) if declared is None else declared
        files = upload_prefix(upload_id) + f"{FILES_DIR}/"
        try:
            manifest, brief = self._accept(index, files)
        except UploadError:
            self._discard(upload_id)
            raise
        if not keep:
            self._discard(upload_id)
        return Kept(index, manifest, brief)

    def _accept(self, index: BundleIndex, files: str) -> tuple[RunManifest, bytes | None]:
        """Check the uploaded files and copy them under the content hash. An upload that cannot
        be accepted raises UploadError, once every worker has stopped. Returns the manifest and
        the brief's bytes as they were hashed, when they were held."""
        problems, versions, captured = file_problems(self._objects, index, files)
        manifest = None
        if not problems:
            manifest, problems = input_problems(
                index, lambda path: checked(self._objects, index, files, path, captured)
            )
        if problems or manifest is None:
            raise UploadError(problems)

        kept = inputs_prefix(index.content_sha256)
        existing = self._objects.read(kept + INDEX_FILE)
        if existing is None:
            entries = {entry.path: entry for entry in index.files}
            self._objects.parallel(
                lambda path: self._keep(
                    files + path, f"{kept}{FILES_DIR}/{path}", entries[path], versions[path]
                ),
                list(versions),
            )
            data = canonical_json(manifest) + b"\n"
            stored = self._objects.create(kept + MANIFEST_FILE, data)
            if stored is not None and stored != data:
                raise StoreError(f"a different manifest is already kept under {kept}")
            winner = self._objects.create(kept + INDEX_FILE, dump(index))
            if winner is not None:
                require_same(winner, index)
        else:
            require_same(existing, index)
            self._repair(kept, index, files, versions, canonical_json(manifest) + b"\n")
        return manifest, captured.get(BRIEF_FILE)

    def _repair(
        self, kept: str, index: BundleIndex, files: str, versions: dict[str, str], manifest: bytes
    ) -> None:
        """Copy again, from the verified upload, whatever a kept revision lost or had changed."""

        def repair(entry: BundleFile) -> None:
            target = f"{kept}{FILES_DIR}/{entry.path}"
            if not self._objects.intact(target, entry):
                self._keep(files + entry.path, target, entry, versions[entry.path])

        self._objects.parallel(repair, index.files)
        if self._objects.read(kept + MANIFEST_FILE) != manifest:
            self._objects.put(kept + MANIFEST_FILE, manifest)

    @_bounded
    def index(self, content_sha256: str) -> BundleIndex:
        return self._remembered("index", content_sha256, lambda: self._read_index(content_sha256))

    def _read_index(self, content_sha256: str) -> BundleIndex:
        require_hash(content_sha256)
        data = self._objects.read(inputs_prefix(content_sha256) + INDEX_FILE)
        if data is None:
            raise UnknownInputsError(f"no inputs {content_sha256}")
        index = parse_index(data)
        if index.content_sha256 != content_sha256:
            raise StoreError(f"the index under {content_sha256} describes other inputs")
        return index

    @_bounded
    def kept(self, content_sha256: str) -> Kept:
        """The index and manifest kept under a content hash, each read once."""
        index = self.index(content_sha256)
        return Kept(index, self._manifest_of(content_sha256, index))

    @_bounded
    def manifest(self, content_sha256: str) -> RunManifest:
        return self._manifest_of(content_sha256, None)

    def _manifest_of(self, content_sha256: str, index: BundleIndex | None) -> RunManifest:
        def read() -> RunManifest:
            known = self.index(content_sha256) if index is None else index
            return self._stored_manifest(content_sha256, known)

        return self._remembered("manifest", content_sha256, read)

    def _stored_manifest(self, content_sha256: str, index: BundleIndex) -> RunManifest:
        manifest = load_record(
            RunManifest,
            self._objects.get(inputs_prefix(content_sha256) + MANIFEST_FILE),
            f"the manifest under {content_sha256}",
            DamagedManifestError,
        )
        if manifest_hash(manifest) != index.manifest_sha256:
            raise DamagedManifestError(f"the manifest under {content_sha256} is damaged")
        return manifest

    @_bounded
    def input_file(self, content_sha256: str, path: str, index: BundleIndex | None = None) -> Path:
        """One stored file, verified against its index and kept under the cache. `index` is the
        one `index` or `kept` returned for this hash, which saves reading it again."""
        known = self.index(content_sha256) if index is None else index
        entry = next((item for item in known.files if item.path == path), None)
        if entry is None:
            raise StoreError(f"{path} is not among the inputs {content_sha256}")
        target = cache_path(self.cache, content_sha256, path)
        if target.exists() and measure(target) == (entry.size, entry.sha256):
            target.chmod(0o444)
            return target
        key = f"{inputs_prefix(content_sha256)}{FILES_DIR}/{path}"
        descriptor, draft = tempfile.mkstemp(dir=target.parent, prefix=".")
        try:
            with os.fdopen(descriptor, "wb") as file:
                size, sha256, _ = self._objects.measure(key, file)
            if (size, sha256) != (entry.size, entry.sha256):
                raise StoreError(f"{path} under {content_sha256} does not match its index")
            Path(draft).chmod(0o444)
            Path(draft).replace(target)
        except BaseException:
            Path(draft).unlink(missing_ok=True)
            raise
        return target

    def _upload_index(self, upload_id: str) -> BundleIndex:
        data = (
            self._objects.read(upload_prefix(upload_id) + INDEX_FILE)
            if UPLOAD_ID.fullmatch(upload_id)
            else None
        )
        if data is None:
            raise UnknownUploadError(f"no upload {upload_id}")
        return parse_index(data)

    def _keep(self, source: str, target: str, entry: BundleFile, version: str) -> None:
        """Copy one verified file into the inputs and check what arrived."""
        try:
            if entry.size < PART:
                self._copy_whole(source, target, entry, version)
            else:
                self._objects.call(
                    partial(
                        self.client.copy,
                        {"Bucket": self.bucket, "Key": source},
                        self.bucket,
                        target,
                        Config=_TRANSFER,
                        ExtraArgs={"CopySourceIfMatch": version, "ChecksumAlgorithm": "SHA256"},
                    )
                )
                self._verify_kept(target, entry)
        except PreconditionError as error:
            raise UploadError([f"{entry.path} changed while it was kept"]) from error
        except ObjectMissingError as error:
            raise UploadError([f"{entry.path} was not uploaded"]) from error

    def _copy_whole(self, source: str, target: str, entry: BundleFile, version: str) -> None:
        """One CopyObject of the version that was verified. The checksum S3 reports for the copy
        is the proof it arrived; without one the object is read back."""
        reply = self._objects.call(
            partial(
                self.client.copy_object,
                Bucket=self.bucket,
                Key=target,
                CopySource={"Bucket": self.bucket, "Key": source},
                CopySourceIfMatch=version,
                ChecksumAlgorithm="SHA256",
            )
        )
        stored = reply.get("CopyObjectResult", {}).get("ChecksumSHA256")
        if stored != b64(bytes.fromhex(entry.sha256)):
            self._verify_kept(target, entry)

    def _verify_kept(self, key: str, entry: BundleFile) -> None:
        if not self._objects.intact(key, entry):
            raise PreconditionError(key)

    def _sweep(self) -> None:
        """Remove uploads whose index is a day old, at most once an hour in this process.

        An upload with no index goes when its oldest object is a day old. Only uploads/ is read.
        """
        now = time.monotonic()
        if self._swept is not None and now - self._swept < SWEEP_INTERVAL:
            return
        self._swept = now
        cutoff = datetime.fromtimestamp(_now() - LEFTOVER_SECONDS, UTC)
        try:
            self._objects.delete(stale_keys(self._objects.listing("uploads/"), cutoff))
        except StoreError as error:
            _LOG.warning("could not sweep old uploads: %s", error)

    def _discard(self, upload_id: str) -> None:
        try:
            self.abandon(upload_id)
        except StoreError as error:
            _LOG.warning("could not remove upload %s: %s", upload_id, error)
