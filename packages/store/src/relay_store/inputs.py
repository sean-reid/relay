"""The bundle input operations the file store and the S3 store both implement."""

from pathlib import Path
from typing import BinaryIO, Protocol

from relay_domain.bundle import BundleIndex
from relay_domain.manifest import RunManifest


class Inputs(Protocol):
    """Uploads in progress and the verified inputs they become, keyed by content hash."""

    def open_upload(self, index: BundleIndex) -> str: ...

    def put(self, upload_id: str, path: str, source: BinaryIO) -> None: ...

    def abandon(self, upload_id: str) -> None: ...

    def finalize(self, upload_id: str) -> BundleIndex: ...

    def index(self, content_sha256: str) -> BundleIndex: ...

    def manifest(self, content_sha256: str) -> RunManifest: ...

    def input_file(self, content_sha256: str, path: str) -> Path: ...
