"""Bundle inputs in an S3 bucket, with the input operations of LocalStore.

Layout in the bucket:

    uploads/<upload id>/      bundle.json and files/ of an upload in progress
    inputs/<content sha256>/  files/, manifest.json, and bundle.json, which is written last
"""

import base64
import contextlib
import hashlib
import os
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import uuid4

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError

from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.hashing import canonical_json, manifest_hash
from relay_domain.manifest import RunManifest
from relay_store.fsio import dump
from relay_store.local import (
    CHUNK,
    CONTENT_HASH,
    FILES_DIR,
    LEFTOVER_SECONDS,
    MANIFEST_FILE,
    UPLOAD_ID,
    StoreError,
    UploadError,
    measure,
)
from relay_store.verify import input_problems

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

PART = 8 << 20
_TRANSFER = TransferConfig(multipart_threshold=PART, multipart_chunksize=PART)
_ABSENT = {"NoSuchKey", "404", "NotFound"}
_CONFLICT_RETRIES = 5
_DELETE_BATCH = 1000


class S3Inputs:
    """Inputs are complete if and only if inputs/<content sha256>/bundle.json exists.

    Files read for the controller are verified and kept under `cache`.
    """

    def __init__(self, bucket: str, client: "S3Client", cache: Path) -> None:
        self.bucket = bucket
        self.client = client
        self.cache = cache

    def open_upload(self, index: BundleIndex) -> str:
        """Declare the files about to be uploaded. Returns the upload's id."""
        upload_id = uuid4().hex
        self._sweep()
        self._put(_upload(upload_id) + INDEX_FILE, dump(index))
        return upload_id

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
            self.client.upload_fileobj(
                spool,
                self.bucket,
                _upload(upload_id) + f"{FILES_DIR}/{path}",
                ExtraArgs=_checksum(size, digest.digest()),
                Config=_TRANSFER,
            )

    def abandon(self, upload_id: str) -> None:
        """Drop an upload. One that was already kept or dropped is left alone."""
        if UPLOAD_ID.fullmatch(upload_id):
            self._delete(self._keys(_upload(upload_id)))

    def finalize(self, upload_id: str) -> BundleIndex:
        """Verify the upload against its index and keep it under its content hash."""
        index = self._upload_index(upload_id)
        files = _upload(upload_id) + f"{FILES_DIR}/"
        problems, versions = self._file_problems(index, files)
        manifest = None
        if not problems:
            manifest, problems = input_problems(index, lambda path: self._get(files + path))
        if problems or manifest is None:
            self.abandon(upload_id)
            raise UploadError(problems)

        kept = _inputs(index.content_sha256)
        existing = self._read(kept + INDEX_FILE)
        if existing is None:
            for path, version in versions.items():
                self._keep(files + path, f"{kept}{FILES_DIR}/{path}", version, upload_id)
            self._put(kept + MANIFEST_FILE, canonical_json(manifest) + b"\n")
            self._publish(kept + INDEX_FILE, index)
        else:
            self._require_same(existing, index)
        self.abandon(upload_id)
        return index

    def index(self, content_sha256: str) -> BundleIndex:
        _require_hash(content_sha256)
        data = self._read(_inputs(content_sha256) + INDEX_FILE)
        if data is None:
            raise StoreError(f"no inputs {content_sha256}")
        index = _parse_index(data)
        if index.content_sha256 != content_sha256:
            raise StoreError(f"the index under {content_sha256} describes other inputs")
        return index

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

    def input_file(self, content_sha256: str, path: str) -> Path:
        """One stored file, verified against its index and kept under the cache."""
        entry = next((item for item in self.index(content_sha256).files if item.path == path), None)
        if entry is None:
            raise StoreError(f"{path} is not among the inputs {content_sha256}")
        target = self.cache / content_sha256 / FILES_DIR / path
        if target.is_file() and measure(target) == (entry.size, entry.sha256):
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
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

    def _upload_index(self, upload_id: str) -> BundleIndex:
        data = (
            self._read(_upload(upload_id) + INDEX_FILE) if UPLOAD_ID.fullmatch(upload_id) else None
        )
        if data is None:
            raise StoreError(f"no upload {upload_id}")
        return _parse_index(data)

    def _file_problems(self, index: BundleIndex, files: str) -> tuple[list[str], dict[str, str]]:
        """What is wrong with the stored files, and the version of each one that was read."""
        problems = []
        versions = {}
        for entry in index.files:
            try:
                size, sha256, version = self._measure(files + entry.path)
            except ClientError as error:
                if error.response["Error"]["Code"] not in _ABSENT:
                    raise
                problems.append(f"{entry.path} was not uploaded")
                continue
            if (size, sha256) != (entry.size, entry.sha256):
                problems.append(f"{entry.path} does not match the bundle index")
            versions[entry.path] = version
        listed = {entry.path for entry in index.files}
        stored = {key.removeprefix(files) for key in self._keys(files)}
        problems += [f"{path} is not in the bundle index" for path in sorted(stored - listed)]
        return problems, versions

    def _measure(self, key: str, sink: BinaryIO | None = None) -> tuple[int, str, str]:
        """Size and sha256 of what is stored, read back, with the ETag of the bytes read.

        The service checks the bytes against the checksum it recorded when it has one.
        """
        body = self.client.get_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        digest = hashlib.sha256()
        size = 0
        for chunk in body["Body"].iter_chunks(CHUNK):
            digest.update(chunk)
            size += len(chunk)
            if sink is not None:
                sink.write(chunk)
        return size, digest.hexdigest(), body["ETag"]

    def _keep(self, source: str, target: str, version: str, upload_id: str) -> None:
        try:
            self.client.copy(
                {"Bucket": self.bucket, "Key": source},
                self.bucket,
                target,
                Config=_TRANSFER,
                ExtraArgs={"CopySourceIfMatch": version, "ChecksumAlgorithm": "SHA256"},
            )
        except ClientError as error:
            self.abandon(upload_id)
            raise UploadError(
                [f"{source.rsplit(f'/{FILES_DIR}/', 1)[1]} changed while it was kept"]
            ) from error

    def _put(self, key: str, data: bytes) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ChecksumSHA256=_b64(hashlib.sha256(data).digest()),
        )

    def _publish(self, key: str, index: BundleIndex) -> None:
        """Write the marker unless it exists. Losing the race to the same inputs is success."""
        data = dump(index)
        for attempt in range(_CONFLICT_RETRIES):
            try:
                self.client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=data,
                    IfNoneMatch="*",
                    ChecksumSHA256=_b64(hashlib.sha256(data).digest()),
                )
            except ClientError as error:
                code = error.response["Error"]["Code"]
                if code == "PreconditionFailed":
                    winner = self._read(key)
                    if winner is None:
                        continue
                    self._require_same(winner, index)
                    return
                if code != "ConditionalRequestConflict":
                    raise
                time.sleep(0.05 * (attempt + 1))
            else:
                return
        raise StoreError(f"{key} is contended; retry")

    def _require_same(self, kept: bytes, index: BundleIndex) -> None:
        if _parse_index(kept) != index:
            raise StoreError(f"different inputs are already kept under {index.content_sha256}")

    def _get(self, key: str) -> bytes:
        body = self.client.get_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED")
        return bytes(body["Body"].read())

    def _read(self, key: str) -> bytes | None:
        try:
            return self._get(key)
        except ClientError as error:
            if error.response["Error"]["Code"] in _ABSENT:
                return None
            raise

    def _keys(self, prefix: str) -> set[str]:
        return {item["Key"] for item in self._listing(prefix)}

    def _listing(self, prefix: str) -> list[Any]:
        pages = self.client.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        )
        return [item for page in pages for item in page.get("Contents", [])]

    def _sweep(self) -> None:
        """Remove what an interrupted upload left behind a day or more ago."""
        cutoff = datetime.fromtimestamp(time.time() - LEFTOVER_SECONDS, UTC)
        stale = [item["Key"] for item in self._listing("uploads/") if item["LastModified"] < cutoff]
        with contextlib.suppress(ClientError):
            self._delete(stale)

    def _delete(self, keys: set[str] | list[str]) -> None:
        ordered = sorted(keys)
        for start in range(0, len(ordered), _DELETE_BATCH):
            batch: list[ObjectIdentifierTypeDef] = [
                {"Key": key} for key in ordered[start : start + _DELETE_BATCH]
            ]
            self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": batch, "Quiet": True})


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
        raise StoreError(f"no inputs {content_sha256}")


def _parse_index(data: bytes) -> BundleIndex:
    try:
        return BundleIndex.model_validate_json(data)
    except ValueError as error:
        raise StoreError("a stored bundle index is damaged") from error
