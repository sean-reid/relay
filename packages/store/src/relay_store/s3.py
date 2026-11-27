"""Bundle inputs in an S3 bucket, with the input operations of LocalStore.

Layout in the bucket:

    uploads/<upload id>/      bundle.json and files/ of an upload in progress
    inputs/<content sha256>/  files/, manifest.json, and bundle.json, which is written last
"""

import base64
import contextlib
import hashlib
import io
import logging
import os
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import partial, wraps
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import uuid4

from boto3.exceptions import S3UploadFailedError
from boto3.s3.transfer import TransferConfig
from botocore.exceptions import BotoCoreError, ClientError

from relay_domain.bundle import (
    DECISIONS_FILE,
    INDEX_FILE,
    RUN_FILE,
    SOURCE_FILE,
    BundleFile,
    BundleIndex,
)
from relay_domain.hashing import canonical_json, manifest_hash
from relay_domain.manifest import RunManifest
from relay_store.errors import (
    StoreError,
    StoreUnavailableError,
    UnknownInputsError,
    UnknownUploadError,
    UploadError,
)
from relay_store.fsio import dump
from relay_store.local import (
    CHUNK,
    CONTENT_HASH,
    FILES_DIR,
    LEFTOVER_SECONDS,
    MANIFEST_FILE,
    UPLOAD_ID,
    measure,
)
from relay_store.presign import Presigned, presign_put
from relay_store.verify import input_problems

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

PART = 8 << 20
_TRANSFER = TransferConfig(multipart_threshold=PART, multipart_chunksize=PART)
_ABSENT = {"NoSuchKey", "404", "NotFound"}
_TRANSIENT = {
    "SlowDown",
    "Throttling",
    "ThrottlingException",
    "RequestLimitExceeded",
    "RequestThrottled",
    "ServiceUnavailable",
    "InternalError",
}
_ATTEMPTS = 4
_CONFLICT_RETRIES = 5
_DELETE_BATCH = 1000
_CAPTURE = 1 << 20
_CAPTURED = {RUN_FILE, DECISIONS_FILE, SOURCE_FILE}
_DEADLINE_SECONDS = 120.0
_SWEEP_INTERVAL = 60 * 60
_LOG = logging.getLogger(__name__)


def _now() -> float:
    return time.time()


class ObjectMissingError(StoreError):
    pass


class _PreconditionError(StoreError):
    pass


class _ConflictError(StoreError):
    pass


def _bounded[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """Give a public operation its deadline. A call made from inside one shares it."""

    @wraps(method)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        owner = args[0]
        assert isinstance(owner, S3Inputs)
        if getattr(owner._clock, "deadline", None) is not None:
            return method(*args, **kwargs)
        owner._clock.deadline = time.monotonic() + owner.deadline
        try:
            return method(*args, **kwargs)
        finally:
            owner._clock.deadline = None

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
        self._swept: float | None = None
        self._clock = threading.local()

    @_bounded
    def open_upload(self, index: BundleIndex) -> str:
        """Declare the files about to be uploaded. Returns the upload's id."""
        upload_id = uuid4().hex
        self._sweep()
        self._put(_upload(upload_id) + INDEX_FILE, dump(index))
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
            with _mapped():
                self.client.upload_fileobj(
                    spool,
                    self.bucket,
                    _upload(upload_id) + f"{FILES_DIR}/{path}",
                    ExtraArgs=_checksum(size, digest.digest()),
                    Config=_TRANSFER,
                )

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
        with _mapped():
            return [
                presign_put(
                    self.client,
                    self.bucket,
                    _upload(upload_id) + f"{FILES_DIR}/{path}",
                    entries[path],
                    expires_seconds,
                )
                for path in paths
            ]

    @_bounded
    def abandon(self, upload_id: str) -> None:
        """Drop an upload. One that was already kept or dropped is left alone."""
        if UPLOAD_ID.fullmatch(upload_id):
            self._delete(self._keys(_upload(upload_id)))

    @_bounded
    def finalize(self, upload_id: str, keep: bool = False) -> BundleIndex:
        """Verify the upload against its index and keep it under its content hash.

        A rejected upload is dropped. An accepted one is dropped too unless `keep` is set, in
        which case it stays until `abandon`, so a caller that fails after this can finalize again.
        """
        index = self._upload_index(upload_id)
        files = _upload(upload_id) + f"{FILES_DIR}/"
        problems, versions, captured = self._file_problems(index, files)
        manifest = None
        if not problems:
            manifest, problems = input_problems(
                index, lambda path: self._checked(index, files, path, captured)
            )
        if problems or manifest is None:
            self._discard(upload_id)
            raise UploadError(problems)

        kept = _inputs(index.content_sha256)
        existing = self._read(kept + INDEX_FILE)
        if existing is None:
            entries = {entry.path: entry for entry in index.files}
            for path, version in versions.items():
                self._keep(files + path, f"{kept}{FILES_DIR}/{path}", entries[path], version)
            data = canonical_json(manifest) + b"\n"
            stored = self._create(kept + MANIFEST_FILE, data)
            if stored is not None and stored != data:
                raise StoreError(f"a different manifest is already kept under {kept}")
            winner = self._create(kept + INDEX_FILE, dump(index))
            if winner is not None:
                _require_same(winner, index)
        else:
            _require_same(existing, index)
            self._repair(kept, index, files, versions, canonical_json(manifest) + b"\n")
        if not keep:
            self._discard(upload_id)
        return index

    def _repair(
        self, kept: str, index: BundleIndex, files: str, versions: dict[str, str], manifest: bytes
    ) -> None:
        """Copy again, from the verified upload, whatever a kept revision lost or had changed."""
        for entry in index.files:
            target = f"{kept}{FILES_DIR}/{entry.path}"
            if not self._intact(target, entry):
                self._keep(files + entry.path, target, entry, versions[entry.path])
        if self._read(kept + MANIFEST_FILE) != manifest:
            self._put(kept + MANIFEST_FILE, manifest)

    @_bounded
    def index(self, content_sha256: str) -> BundleIndex:
        _require_hash(content_sha256)
        data = self._read(_inputs(content_sha256) + INDEX_FILE)
        if data is None:
            raise UnknownInputsError(f"no inputs {content_sha256}")
        index = _parse_index(data)
        if index.content_sha256 != content_sha256:
            raise StoreError(f"the index under {content_sha256} describes other inputs")
        return index

    @_bounded
    def manifest(self, content_sha256: str) -> RunManifest:
        index = self.index(content_sha256)
        try:
            manifest = RunManifest.model_validate_json(
                self._get(_inputs(content_sha256) + MANIFEST_FILE)
            )
        except ValueError as error:
            raise StoreError(f"the manifest under {content_sha256} is damaged") from error
        if manifest_hash(manifest) != index.manifest_sha256:
            raise StoreError(f"the manifest under {content_sha256} is damaged")
        return manifest

    @_bounded
    def input_file(self, content_sha256: str, path: str) -> Path:
        """One stored file, verified against its index and kept under the cache."""
        entry = next((item for item in self.index(content_sha256).files if item.path == path), None)
        if entry is None:
            raise StoreError(f"{path} is not among the inputs {content_sha256}")
        target = self._cache_path(content_sha256, path)
        if target.exists() and measure(target) == (entry.size, entry.sha256):
            target.chmod(0o444)
            return target
        key = f"{_inputs(content_sha256)}{FILES_DIR}/{path}"
        descriptor, draft = tempfile.mkstemp(dir=target.parent, prefix=".")
        try:
            with os.fdopen(descriptor, "wb") as file:
                size, sha256, _ = self._measure(key, file)
            if (size, sha256) != (entry.size, entry.sha256):
                raise StoreError(f"{path} under {content_sha256} does not match its index")
            Path(draft).chmod(0o444)
            Path(draft).replace(target)
        except BaseException:
            Path(draft).unlink(missing_ok=True)
            raise
        return target

    def _cache_path(self, content_sha256: str, path: str) -> Path:
        """The cached location of a file, with every directory above it made and none a link."""
        self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = self.cache / content_sha256 / FILES_DIR / path
        current = self.cache
        for part in target.relative_to(self.cache).parts[:-1]:
            current = current / part
            try:
                mode = current.lstat().st_mode
            except FileNotFoundError:
                current.mkdir(exist_ok=True)
                mode = current.lstat().st_mode
            if not stat.S_ISDIR(mode):
                raise StoreError(f"the cache holds something other than a directory at {current}")
        try:
            mode = target.lstat().st_mode
        except FileNotFoundError:
            return target
        if not stat.S_ISREG(mode):
            raise StoreError(f"the cache holds something other than a file at {target}")
        return target

    def _upload_index(self, upload_id: str) -> BundleIndex:
        data = (
            self._read(_upload(upload_id) + INDEX_FILE) if UPLOAD_ID.fullmatch(upload_id) else None
        )
        if data is None:
            raise UnknownUploadError(f"no upload {upload_id}")
        return _parse_index(data)

    def _file_problems(
        self, index: BundleIndex, files: str
    ) -> tuple[list[str], dict[str, str], dict[str, bytes]]:
        """What is wrong with the stored files, the version of each one read, and small contents."""
        problems = []
        versions = {}
        captured = {}
        for entry in index.files:
            wanted = entry.path in _CAPTURED and entry.size <= _CAPTURE
            sink = io.BytesIO() if wanted else None
            try:
                size, sha256, version = self._measure(files + entry.path, sink)
            except ObjectMissingError:
                problems.append(f"{entry.path} was not uploaded")
                continue
            if (size, sha256) != (entry.size, entry.sha256):
                problems.append(f"{entry.path} does not match the bundle index")
            elif sink is not None:
                captured[entry.path] = sink.getvalue()
            versions[entry.path] = version
        listed = {entry.path for entry in index.files}
        stored = {key.removeprefix(files) for key in self._keys(files)}
        problems += [f"{path} is not in the bundle index" for path in sorted(stored - listed)]
        return problems, versions, captured

    def _checked(
        self, index: BundleIndex, files: str, path: str, captured: dict[str, bytes]
    ) -> bytes:
        """The bytes of a file as they were hashed, or read again and compared when not held."""
        if path in captured:
            return captured[path]
        entry = next(item for item in index.files if item.path == path)
        data = self._get(files + path)
        if (len(data), hashlib.sha256(data).hexdigest()) != (entry.size, entry.sha256):
            raise UploadError([f"{path} changed while it was checked"])
        return data

    def _measure(self, key: str, sink: BinaryIO | None = None) -> tuple[int, str, str]:
        """Size and sha256 of what is stored, read back, with the ETag of the bytes read.

        The service checks the bytes against the checksum it recorded when it has one.
        """
        body = self._call(
            partial(self.client.get_object, Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        )
        digest = hashlib.sha256()
        size = 0
        with _mapped():
            for chunk in body["Body"].iter_chunks(CHUNK):
                digest.update(chunk)
                size += len(chunk)
                if sink is not None:
                    sink.write(chunk)
        return size, digest.hexdigest(), body["ETag"]

    def _keep(self, source: str, target: str, entry: BundleFile, version: str) -> None:
        """Copy one verified file into the inputs and check what arrived."""
        try:
            self._call(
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
        except _PreconditionError as error:
            self._discard(source.split("/", 2)[1])
            raise UploadError([f"{entry.path} changed while it was kept"]) from error

    def _verify_kept(self, key: str, entry: BundleFile) -> None:
        if not self._intact(key, entry):
            raise _PreconditionError(key)

    def _intact(self, key: str, entry: BundleFile) -> bool:
        """Whether the object matches the index, by its stored SHA-256 or by reading it back."""
        try:
            head = self._call(
                partial(
                    self.client.head_object, Bucket=self.bucket, Key=key, ChecksumMode="ENABLED"
                )
            )
        except ObjectMissingError:
            return False
        checksum = head.get("ChecksumSHA256")
        if checksum and head.get("ChecksumType") != "COMPOSITE" and "-" not in checksum:
            return checksum == _b64(bytes.fromhex(entry.sha256))
        try:
            return self._measure(key)[:2] == (entry.size, entry.sha256)
        except ObjectMissingError:
            return False

    def _put(self, key: str, data: bytes) -> None:
        self._call(
            partial(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=data,
                ChecksumSHA256=_b64(hashlib.sha256(data).digest()),
            )
        )

    def _create(self, key: str, data: bytes) -> bytes | None:
        """Write the object unless it exists. None when written, else the bytes already there."""
        for attempt in range(_CONFLICT_RETRIES):
            self._check_deadline()
            try:
                self._call(
                    partial(
                        self.client.put_object,
                        Bucket=self.bucket,
                        Key=key,
                        Body=data,
                        IfNoneMatch="*",
                        ChecksumSHA256=_b64(hashlib.sha256(data).digest()),
                    )
                )
            except _PreconditionError:
                existing = self._read(key)
                if existing is not None:
                    return existing
            except _ConflictError:
                time.sleep(0.05 * (attempt + 1))
            else:
                return None
        raise StoreError(f"{key} is contended; retry")

    def _get(self, key: str) -> bytes:
        def read() -> bytes:
            body = self.client.get_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
            return bytes(body["Body"].read())

        return self._call(read)

    def _read(self, key: str) -> bytes | None:
        try:
            return self._get(key)
        except ObjectMissingError:
            return None

    def _keys(self, prefix: str) -> set[str]:
        return {item["Key"] for item in self._listing(prefix)}

    def _listing(self, prefix: str) -> list[Any]:
        with _mapped():
            pages = self.client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
            return [item for page in pages for item in page.get("Contents", [])]

    def _sweep(self) -> None:
        """Remove uploads whose index is a day old, at most once an hour in this process.

        An upload with no index goes when its oldest object is a day old. Only uploads/ is read.
        """
        now = time.monotonic()
        if self._swept is not None and now - self._swept < _SWEEP_INTERVAL:
            return
        self._swept = now
        cutoff = datetime.fromtimestamp(_now() - LEFTOVER_SECONDS, UTC)
        try:
            uploads: dict[str, list[Any]] = {}
            for item in self._listing("uploads/"):
                upload_id = item["Key"].split("/", 2)[1]
                if UPLOAD_ID.fullmatch(upload_id):
                    uploads.setdefault(upload_id, []).append(item)
            stale: list[str] = []
            for upload_id, items in uploads.items():
                marker = _upload(upload_id) + INDEX_FILE
                held = next((item for item in items if item["Key"] == marker), None)
                stamp = (held or min(items, key=lambda item: item["LastModified"]))["LastModified"]
                if stamp < cutoff:
                    stale += [item["Key"] for item in items]
            self._delete(stale)
        except StoreError as error:
            _LOG.warning("could not sweep old uploads: %s", error)

    def _discard(self, upload_id: str) -> None:
        try:
            self.abandon(upload_id)
        except StoreError as error:
            _LOG.warning("could not remove upload %s: %s", upload_id, error)

    def _delete(self, keys: set[str] | list[str]) -> None:
        ordered = sorted(keys)
        for start in range(0, len(ordered), _DELETE_BATCH):
            batch: list[ObjectIdentifierTypeDef] = [
                {"Key": key} for key in ordered[start : start + _DELETE_BATCH]
            ]
            response = self._call(
                partial(
                    self.client.delete_objects,
                    Bucket=self.bucket,
                    Delete={"Objects": batch, "Quiet": True},
                )
            )
            failures = response.get("Errors", [])
            if failures:
                raise StoreError(
                    f"could not delete {len(failures)} objects, starting with "
                    f"{failures[0].get('Key')}: {failures[0].get('Code')}"
                )

    def _check_deadline(self) -> None:
        deadline = getattr(self._clock, "deadline", None)
        if deadline is not None and time.monotonic() > deadline:
            raise StoreUnavailableError(f"the deadline of {self.deadline:g} seconds passed")

    def _call[T](self, request: Callable[[], T]) -> T:
        """Run a request. Throttling and server errors are retried; the rest become StoreError."""
        for attempt in range(_ATTEMPTS):
            self._check_deadline()
            try:
                return request()
            except StoreError:
                raise
            except Exception as error:
                if attempt + 1 < _ATTEMPTS and _transient(error):
                    time.sleep(0.1 * 2**attempt)
                    continue
                translated = _translate(error)
                if translated is None:
                    raise
                raise translated from error
        raise AssertionError("unreachable")


@contextlib.contextmanager
def _mapped() -> Iterator[None]:
    try:
        yield
    except StoreError:
        raise
    except Exception as error:
        translated = _translate(error)
        if translated is None:
            raise
        raise translated from error


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _status(error: ClientError) -> int:
    return int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))


def _transient(error: Exception) -> bool:
    return isinstance(error, ClientError) and (_code(error) in _TRANSIENT or _status(error) >= 500)


def _translate(error: Exception) -> StoreError | None:
    """The StoreError an S3 failure becomes, or None for an exception that is not S3's."""
    if isinstance(error, ClientError):
        code = _code(error)
        if code in _ABSENT:
            return ObjectMissingError(f"S3 has no such object ({code})")
        if _status(error) == 412 or code == "PreconditionFailed":
            return _PreconditionError(f"S3 refused a conditional request ({code})")
        if _status(error) == 409 or code == "ConditionalRequestConflict":
            return _ConflictError(f"S3 reported a conflicting request ({code})")
        if _transient(error):
            return StoreUnavailableError(f"S3 is not answering: {code or _status(error)}")
        return StoreError(f"S3 refused the request: {code or _status(error)}")
    if isinstance(error, S3UploadFailedError):
        cause = error.__context__
        code = _code(cause) if isinstance(cause, ClientError) else "unknown"
        if isinstance(cause, ClientError) and _transient(cause):
            return StoreUnavailableError(f"S3 is not answering: {code}")
        return StoreError(f"S3 refused the upload: {code}")
    if isinstance(error, BotoCoreError):
        return StoreUnavailableError(f"S3 could not be reached: {type(error).__name__}")
    return None


def _checksum(size: int, digest: bytes) -> dict[str, str]:
    if size < PART:
        return {"ChecksumSHA256": _b64(digest)}
    return {"ChecksumAlgorithm": "SHA256"}


def _b64(digest: bytes) -> str:
    return base64.b64encode(digest).decode()


def _upload(upload_id: str) -> str:
    return f"uploads/{upload_id}/"


def _inputs(content_sha256: str) -> str:
    return f"inputs/{content_sha256}/"


def _require_hash(content_sha256: str) -> None:
    if not CONTENT_HASH.fullmatch(content_sha256):
        raise UnknownInputsError(f"no inputs {content_sha256}")


def _require_same(kept: bytes, index: BundleIndex) -> None:
    if _parse_index(kept) != index:
        raise StoreError(f"different inputs are already kept under {index.content_sha256}")


def _parse_index(data: bytes) -> BundleIndex:
    try:
        return BundleIndex.model_validate_json(data)
    except ValueError as error:
        raise StoreError("a stored bundle index is damaged") from error
