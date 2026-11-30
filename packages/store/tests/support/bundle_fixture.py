import hashlib
import io
import json
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, NamedTuple, Protocol

from relay_domain.bundle import BundleFile, BundleIndex, content_hash
from relay_domain.events import Actor
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_store.records import Submission
from relay_store.report import build
from relay_store.scratch import Scratch

REFERENCE = Path(__file__).parents[4] / "fixtures" / "handoffs" / "finite-model-demo"
COMMIT = "1111111111111111111111111111111111111111"
HELD_OUT = "heldout/lean/challenges/Reachability.lean"


class Uploads(Protocol):
    def open_upload(self, index: BundleIndex) -> str: ...

    def put(self, upload_id: str, path: str, source: BinaryIO) -> None: ...

    def finalize(self, upload_id: str) -> BundleIndex: ...


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Bundle:
    """A complete bundle held in memory, with the index a correct prepare would write."""

    def __init__(self) -> None:
        source_bundle = b"# v2 git bundle\nnot a real pack\n"
        source = {
            "schema_version": "1.0",
            "repository": "OWNER/REPO",
            "commit": COMMIT,
            "base_commit": COMMIT,
            "checkpoint": False,
            "captured_paths": [],
            "excluded_paths": [],
            "submodules": [],
            "lfs_paths": [],
            "source_bundle": "source.bundle",
            "source_bundle_sha256": _sha(source_bundle),
        }
        decision = {"id": "api-shape", "summary": "Use an iterator API.", "status": "decided"}
        self.files: dict[str, bytes] = {
            "run.yaml": (REFERENCE / "run.yaml").read_bytes(),
            "acceptance.json": (REFERENCE / "acceptance.json").read_bytes(),
            "brief.md": b"# Goal\n\nImplement the reachability API.\n",
            "context.json": json.dumps({"schema_version": "1.0", "tasks": {}}).encode(),
            "decisions.jsonl": json.dumps(decision).encode() + b"\n",
            "source.json": json.dumps(source).encode(),
            "source.bundle": source_bundle,
            "attachments/notes.pdf": b"%PDF-1.7 demo",
            HELD_OUT: (REFERENCE / HELD_OUT).read_bytes(),
        }

    def index(self, manifest_sha256: str | None = None) -> BundleIndex:
        files = tuple(
            BundleFile(path=path, sha256=_sha(data), size=len(data))
            for path, data in sorted(self.files.items())
        )
        if manifest_sha256 is None:
            manifest = RunManifest.model_validate(load_yaml(self.files["run.yaml"].decode()))
            manifest_sha256 = manifest_hash(manifest)
        return BundleIndex(
            schema_version="1.0",
            manifest_sha256=manifest_sha256,
            content_sha256=content_hash(files),
            files=files,
        )

    def upload(self, store: Uploads, index: BundleIndex | None = None) -> str:
        upload_id = store.open_upload(index or self.index())
        for path, data in self.files.items():
            store.put(upload_id, path, io.BytesIO(data))
        return upload_id

    def store_in(self, store: Uploads) -> str:
        return store.finalize(self.upload(store)).content_sha256


class Stores(Protocol):
    def index(self, content_sha256: str) -> BundleIndex: ...

    def manifest(self, content_sha256: str) -> RunManifest: ...

    def submit(
        self, index: BundleIndex, manifest: RunManifest, key: str, actor: Actor, now: datetime
    ) -> Submission: ...


def submit_stored(
    store: Stores, content_sha256: str, key: str, actor: Actor, now: datetime
) -> Submission:
    """Queue a run from inputs the store already holds, as a caller that read them would."""
    return store.submit(
        store.index(content_sha256), store.manifest(content_sha256), key, actor, now
    )


class Seam(NamedTuple):
    records: LocalStore
    inputs: LocalStore
    scratch: Scratch


def seam(store: LocalStore) -> Seam:
    """The file store as the records, inputs, and scratch a controller takes."""
    return Seam(store, store, store.scratch)


def file_evidence(store: LocalStore) -> FileEvidence:
    return FileEvidence(store.scratch)


def built(store: LocalStore, run_id: str) -> dict[str, Any]:
    """The run's report, read from the file store."""
    return build(store, store, file_evidence(store), run_id)
