"""A run store on local disk, standing in for the control API and its object store.

Layout under the root:

    uploads/<upload id>/     an upload in progress, shaped like the inputs it becomes
    inputs/<content sha256>/ bundle.json, manifest.json, and files/, never changed once here
    keys/<sha256 of key>.json  which content and run an idempotency key belongs to
    runs/<run id>/           run.json, events.jsonl, candidate.json, and
                             tasks/<task id>/task.json with attempts/<number>/attempt.json
    work/<run id>/           the controller's git repository and working trees for the run
"""

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, BinaryIO
from uuid import uuid4

from pydantic import StringConstraints

from relay_domain.base import Contract
from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.events import Actor, Event
from relay_domain.hashing import canonical_json
from relay_domain.identifiers import Sha256
from relay_domain.manifest import RunManifest
from relay_domain.runs import IdempotencyKey, RunRecord, queue
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord, advance
from relay_store.verify import input_problems

MANIFEST_FILE = "manifest.json"
RUN_RECORD_FILE = "run.json"
EVENTS_FILE = "events.jsonl"
CANDIDATE_FILE = "candidate.json"
_FILES = "files"
_CHUNK = 1 << 20
_UPLOAD_ID = re.compile(r"[0-9a-f]{32}")
_RUN_REFERENCE = re.compile(r"[0-9a-f-]{4,36}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_TAKEN = (errno.EEXIST, errno.ENOTEMPTY)
LEFTOVER_SECONDS = 24 * 60 * 60


def default_root() -> Path:
    return Path.home() / ".relay" / "store"


class StoreError(Exception):
    pass


class UploadError(StoreError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class IdempotencyConflictError(StoreError):
    pass


class UnknownRunError(StoreError):
    pass


class Claim(Contract):
    key: IdempotencyKey
    content_sha256: Sha256
    run_id: Annotated[
        str, StringConstraints(pattern=r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
    ]


@dataclass(frozen=True)
class Submission:
    run: RunRecord
    created: bool


class LocalStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def open_upload(self, index: BundleIndex) -> str:
        """Declare the files about to be uploaded. Returns the upload's id."""
        upload_id = uuid4().hex
        staging = self.root / "uploads" / upload_id
        self._sweep()
        self._make(staging / _FILES)
        try:
            _write(staging / INDEX_FILE, _dump(index))
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return upload_id

    def put(self, upload_id: str, path: str, source: BinaryIO) -> None:
        """Store one declared file, refusing bytes that differ from what was declared."""
        staging = self._staging(upload_id)
        index = _read_index(staging)
        entry = next((item for item in index.files if item.path == path), None)
        if entry is None:
            raise UploadError([f"{path} is not in the bundle index"])
        target = staging / _FILES / path
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with target.open("wb") as file:
            while chunk := source.read(_CHUNK):
                digest.update(chunk)
                size += len(chunk)
                file.write(chunk)
        if (size, digest.hexdigest()) != (entry.size, entry.sha256):
            target.unlink()
            raise UploadError([f"{path} does not match the bundle index"])

    def abandon(self, upload_id: str) -> None:
        """Drop an upload. One that was already kept or dropped is left alone."""
        if _UPLOAD_ID.fullmatch(upload_id):
            shutil.rmtree(self.root / "uploads" / upload_id, ignore_errors=True)

    def finalize(self, upload_id: str) -> BundleIndex:
        """Verify the upload against its index and keep it under its content hash."""
        staging = self._staging(upload_id)
        index = _read_index(staging)
        files = staging / _FILES
        problems = _file_problems(index, files)
        manifest = None
        if not problems:
            manifest, problems = input_problems(index, lambda path: (files / path).read_bytes())
        if problems or manifest is None:
            self.abandon(upload_id)
            raise UploadError(problems)

        _write(staging / MANIFEST_FILE, canonical_json(manifest) + b"\n")
        for path in staging.rglob("*"):
            if path.is_file():
                path.chmod(0o444)
        _sync_tree(staging)
        kept = self.root / "inputs" / index.content_sha256
        self._make(kept.parent)
        try:
            staging.rename(kept)
        except OSError as error:
            if error.errno not in _TAKEN:
                raise
            self.abandon(upload_id)
        _sync(kept.parent)
        return index

    def index(self, content_sha256: str) -> BundleIndex:
        return _read_index(self._inputs(content_sha256))

    def manifest(self, content_sha256: str) -> RunManifest:
        text = (self._inputs(content_sha256) / MANIFEST_FILE).read_text(encoding="utf-8")
        return RunManifest.model_validate_json(text)

    def input_file(self, content_sha256: str, path: str) -> Path:
        index = self.index(content_sha256)
        if all(entry.path != path for entry in index.files):
            raise StoreError(f"{path} is not among the inputs {content_sha256}")
        return self._inputs(content_sha256) / _FILES / path

    def existing(self, key: str, content_sha256: str) -> RunRecord | None:
        """The run this key already queued, if it has one. The content must be the same."""
        claim = self._claim(key)
        if claim is None:
            return None
        self._require_same_content(claim, content_sha256)
        return self.run(claim.run_id) if self._written(claim) else None

    def submit(self, content_sha256: str, key: str, actor: Actor, now: datetime) -> Submission:
        """Queue a run from stored inputs. A key names one run for as long as the store lives."""
        index = self.index(content_sha256)
        manifest = self.manifest(content_sha256)
        claim = self._take(Claim(key=key, content_sha256=content_sha256, run_id=str(uuid4())))
        self._require_same_content(claim, content_sha256)
        record, event = queue(
            manifest,
            index,
            run_id=claim.run_id,
            idempotency_key=key,
            actor=actor,
            at=now,
            event_id=uuid4(),
        )
        created = self._create_run(record, event)
        return Submission(run=self.run(claim.run_id), created=created)

    def run(self, reference: str) -> RunRecord:
        """Read a run by its id or by a prefix of it that names one run."""
        directory = self._run_directory(reference)
        return RunRecord.model_validate_json((directory / RUN_RECORD_FILE).read_text("utf-8"))

    def events(self, run_id: str) -> tuple[Event, ...]:
        lines = (self._run_directory(run_id) / EVENTS_FILE).read_text("utf-8").splitlines()
        return tuple(Event.model_validate_json(line) for line in lines if line)

    def run_directory(self, reference: str) -> Path:
        return self._run_directory(reference)

    def workspace(self, run_id: str) -> Path:
        return self.root / "work" / self.run(run_id).run_id

    def create(self, record: TaskRecord | AttemptRecord) -> None:
        """Write a new task or attempt record. One that exists already is an error."""
        path = self._record_path(record)
        with self._locked(record.run_id):
            if path.exists():
                raise StoreError(f"{path.parent.name} already has a record")
            self._make(path.parent)
            _replace(path, _dump(record))

    def advance[R: (RunRecord, TaskRecord, AttemptRecord)](
        self,
        record: R,
        target: RunState | TaskState | AttemptState,
        *,
        actor: Actor,
        at: datetime,
        rationale: str,
        evidence: tuple[str, ...] = (),
    ) -> R:
        """Move a record to a new state with its event, if nobody moved it since it was read.

        The event is appended before the record is replaced; a move whose event an interrupted
        call already appended writes the record only.
        """
        path = self._record_path(record)
        with self._locked(record.run_id):
            stored = type(record).model_validate_json(path.read_text("utf-8"))
            moved, event = advance(
                record,
                target,
                stored_version=stored.version,
                actor=actor,
                at=at,
                event_id=uuid4(),
                rationale=rationale,
                evidence=evidence,
            )
            if not self._recorded(record.run_id, event):
                with (self._run_directory(record.run_id) / EVENTS_FILE).open("ab") as file:
                    file.write(event.model_dump_json().encode() + b"\n")
                    file.flush()
                    os.fsync(file.fileno())
            _replace(path, _dump(moved))
        return moved

    def _recorded(self, run_id: str, event: Event) -> bool:
        """True when the entity's latest event is this very move, left by an interrupted write."""
        same = [
            earlier
            for earlier in self.events(run_id)
            if (earlier.entity, earlier.task_id, earlier.attempt_id)
            == (event.entity, event.task_id, event.attempt_id)
        ]
        return bool(same) and (
            (same[-1].prior_state, same[-1].new_state, same[-1].new_version)
            == (event.prior_state, event.new_state, event.new_version)
        )

    def tasks(self, run_id: str) -> tuple[TaskRecord, ...]:
        paths = sorted((self._run_directory(run_id) / "tasks").glob("*/task.json"))
        return tuple(TaskRecord.model_validate_json(path.read_text("utf-8")) for path in paths)

    def attempts(self, run_id: str, task_id: str) -> tuple[AttemptRecord, ...]:
        directory = self._run_directory(run_id) / "tasks" / task_id / "attempts"
        found = (
            AttemptRecord.model_validate_json(path.read_text("utf-8"))
            for path in directory.glob("*/attempt.json")
        )
        return tuple(sorted(found, key=lambda attempt: attempt.number))

    def candidate(self, run_id: str) -> CandidateRecord | None:
        try:
            text = (self._run_directory(run_id) / CANDIDATE_FILE).read_text("utf-8")
        except FileNotFoundError:
            return None
        return CandidateRecord.model_validate_json(text)

    def save_candidate(self, record: CandidateRecord) -> None:
        with self._locked(record.run_id):
            _replace(self._run_directory(record.run_id) / CANDIDATE_FILE, _dump(record))

    def _record_path(self, record: RunRecord | TaskRecord | AttemptRecord) -> Path:
        directory = self._run_directory(record.run_id)
        if isinstance(record, RunRecord):
            return directory / RUN_RECORD_FILE
        task = directory / "tasks" / record.task_id
        if isinstance(record, TaskRecord):
            return task / "task.json"
        return task / "attempts" / str(record.number) / "attempt.json"

    @contextlib.contextmanager
    def _locked(self, run_id: str) -> Iterator[None]:
        with (self._run_directory(run_id) / "lock").open("ab") as file:
            fcntl.flock(file, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(file, fcntl.LOCK_UN)

    def _staging(self, upload_id: str) -> Path:
        staging = self.root / "uploads" / upload_id
        if not _UPLOAD_ID.fullmatch(upload_id) or not staging.is_dir():
            raise StoreError(f"no upload {upload_id}")
        return staging

    def _inputs(self, content_sha256: str) -> Path:
        directory = self.root / "inputs" / content_sha256
        if not _SHA256.fullmatch(content_sha256) or not directory.is_dir():
            raise StoreError(f"no inputs {content_sha256}")
        return directory

    def _run_directory(self, reference: str) -> Path:
        runs = self.root / "runs"
        found = (
            sorted(path for path in runs.glob(f"{reference}*") if path.is_dir())
            if _RUN_REFERENCE.fullmatch(reference) and runs.is_dir()
            else []
        )
        if not found:
            raise UnknownRunError(f"no run {reference}")
        if len(found) > 1:
            raise UnknownRunError(f"{reference} matches {len(found)} runs; give more of the id")
        return found[0]

    def _make(self, directory: Path) -> None:
        """Create a directory under the root so that its own entry survives a crash."""
        missing = [directory, *directory.parents]
        missing = [path for path in missing if not path.exists()]
        directory.mkdir(parents=True, exist_ok=True)
        for path in missing:
            _sync(path.parent)

    def _sweep(self) -> None:
        """Remove what an interrupted upload or write left behind a day or more ago."""
        cutoff = time.time() - LEFTOVER_SECONDS
        leftovers = [
            *(self.root / "uploads").glob("*"),
            *(self.root / "keys").glob(".*"),
            *(self.root / "runs").glob(".*"),
        ]
        for path in leftovers:
            with contextlib.suppress(OSError):
                if path.lstat().st_mtime >= cutoff:
                    continue
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()

    def _written(self, claim: Claim) -> bool:
        return (self.root / "runs" / claim.run_id / RUN_RECORD_FILE).is_file()

    def _require_same_content(self, claim: Claim, content_sha256: str) -> None:
        if claim.content_sha256 == content_sha256:
            return
        holder = (
            f"belongs to run {claim.run_id}, which was submitted"
            if self._written(claim)
            else "was taken by a submission that did not finish,"
        )
        raise IdempotencyConflictError(
            f"idempotency key {claim.key} {holder} with different content ({claim.content_sha256})"
        )

    def _key_path(self, key: str) -> Path:
        return self.root / "keys" / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    def _claim(self, key: str) -> Claim | None:
        try:
            return Claim.model_validate_json(self._key_path(key).read_text("utf-8"))
        except FileNotFoundError:
            return None

    def _take(self, wanted: Claim) -> Claim:
        """Bind the key to this claim unless it is bound already; return whichever holds."""
        path = self._key_path(wanted.key)
        self._make(path.parent)
        draft = path.with_name(f".{uuid4().hex}")
        _write(draft, _dump(wanted))
        try:
            os.link(draft, path)
        except FileExistsError:
            pass
        except OSError as error:
            raise StoreError(f"{path.parent} cannot hold hard links: {error}") from None
        finally:
            draft.unlink()
        _sync(path.parent)
        held = self._claim(wanted.key)
        assert held is not None
        return held

    def _create_run(self, record: RunRecord, event: Event) -> bool:
        runs = self.root / "runs"
        final = runs / record.run_id
        if final.is_dir():
            return False
        draft = runs / f".{uuid4().hex}"
        self._make(runs)
        draft.mkdir()
        _write(draft / RUN_RECORD_FILE, _dump(record))
        _write(draft / EVENTS_FILE, event.model_dump_json().encode() + b"\n")
        _sync(draft)
        try:
            draft.rename(final)
        except OSError as error:
            shutil.rmtree(draft)
            if error.errno not in _TAKEN:
                raise
            return False
        _sync(runs)
        return True


def _read_index(directory: Path) -> BundleIndex:
    return BundleIndex.model_validate_json((directory / INDEX_FILE).read_text("utf-8"))


def _file_problems(index: BundleIndex, files: Path) -> list[str]:
    problems = []
    listed = {entry.path for entry in index.files}
    for entry in index.files:
        path = files / entry.path
        if not path.is_file() or path.is_symlink():
            problems.append(f"{entry.path} was not uploaded")
        elif _measure(path) != (entry.size, entry.sha256):
            problems.append(f"{entry.path} does not match the bundle index")
    stored = (path for path in sorted(files.rglob("*")) if not path.is_dir() or path.is_symlink())
    problems += [
        f"{relative} is not in the bundle index"
        for relative in (path.relative_to(files).as_posix() for path in stored)
        if relative not in listed
    ]
    return problems


def _measure(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as file:
        while chunk := file.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def _dump(model: Contract) -> bytes:
    return (json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True) + "\n").encode()


def _write(path: Path, data: bytes) -> None:
    with path.open("wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def _replace(path: Path, data: bytes) -> None:
    draft = path.with_name(f".{uuid4().hex}")
    _write(draft, data)
    draft.replace(path)
    _sync(path.parent)


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        # Some filesystems refuse to sync a directory; the files in it are synced already.
        with contextlib.suppress(OSError):
            os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _sync_tree(root: Path) -> None:
    for path in (root, *root.rglob("*")):
        _sync(path)
