"""A run store on local disk, standing in for the control API and its object store.

Layout under the root:

    uploads/<upload id>/     an upload in progress, shaped like the inputs it becomes
    inputs/<content sha256>/ bundle.json, manifest.json, and files/, never changed once here
    keys/<sha256 of key>.json  which content and run an idempotency key belongs to
    runs/<run id>/           run.json, events.jsonl, candidate.json, publish-request.json,
                             summary.json, questions/<question id>.json, hints/<hint id>.json, and
                             tasks/<task id>/task.json with attempts/<number>/attempt.json
    repos/<owner>__<name>/   notes.json, the repository's notes, never named by a run
    work/<run id>/           the controller's git repository and working trees for the run

`scratch` names the run directories, workspaces, and locks among these.
"""

import contextlib
import errno
import hashlib
import os
import re
import shutil
import time
from collections.abc import Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from relay_domain.advice import AdviceRecord
from relay_domain.breaker import BreakerRecord
from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.events import Actor, Event
from relay_domain.hashing import canonical_json
from relay_domain.hints import Hint
from relay_domain.manifest import RunManifest
from relay_domain.progress import UNDER_WAY, LiveStatus, LiveStep
from relay_domain.publishing import PublishRequest
from relay_domain.questions import Question
from relay_domain.runs import RunRecord, queue
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord, advance
from relay_store import (
    journal,
    local_advice,
    local_asks,
    local_breaker,
    local_hints,
    local_live,
    local_questions,
)
from relay_store.claims import RUN_ID, Claim, conflict_message
from relay_store.errors import (
    DamagedManifestError,
    DamagedRecordError,
    IdempotencyConflictError,
    StoreError,
    UnknownInputsError,
    UnknownRunError,
    UnknownUploadError,
    UploadError,
)
from relay_store.fsio import dump as _dump
from relay_store.fsio import replace as _replace
from relay_store.fsio import sync as _sync
from relay_store.fsio import write as _write
from relay_store.hint_rules import delivered
from relay_store.loading import load_file, load_record
from relay_store.publish_requests import Requested, decide, failure
from relay_store.question_rules import answered, one_run
from relay_store.records import (
    QuestionPage,
    RunPage,
    Submission,
    check_limit,
    decode_cursor,
    encode_cursor,
    sort_key,
    sort_key_run_id,
)
from relay_store.scratch import Scratch, run_lock
from relay_store.upload_files import CHUNK, file_problems, sync_tree
from relay_store.verify import input_problems

MANIFEST_FILE = "manifest.json"
RUN_RECORD_FILE = "run.json"
EVENTS_FILE = "events.jsonl"
CANDIDATE_FILE = "candidate.json"
PUBLISH_REQUEST_FILE = "publish-request.json"
SUMMARY_FILE = "summary.json"
FILES_DIR = "files"
UPLOAD_ID = re.compile(r"[0-9a-f]{32}")
CONTENT_HASH = re.compile(r"[0-9a-f]{64}")
RUN_PATTERN = re.compile(RUN_ID)
_CURSOR_FIELDS = frozenset({"k"})
_TAKEN = (errno.EEXIST, errno.ENOTEMPTY)
LEFTOVER_SECONDS = 24 * 60 * 60


def default_root() -> Path:
    return Path.home() / ".relay" / "store"


class LocalStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.scratch = Scratch(root, journaled=True)

    def open_upload(self, index: BundleIndex) -> str:
        """Declare the files about to be uploaded. Returns the upload's id."""
        upload_id = uuid4().hex
        staging = self.root / "uploads" / upload_id
        self._sweep()
        self._make(staging / FILES_DIR)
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
        target = staging / FILES_DIR / path
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        with target.open("wb") as file:
            while chunk := source.read(CHUNK):
                digest.update(chunk)
                size += len(chunk)
                file.write(chunk)
        if (size, digest.hexdigest()) != (entry.size, entry.sha256):
            target.unlink()
            raise UploadError([f"{path} does not match the bundle index"])

    def abandon(self, upload_id: str) -> None:
        """Drop an upload. One that was already kept or dropped is left alone."""
        if UPLOAD_ID.fullmatch(upload_id):
            shutil.rmtree(self.root / "uploads" / upload_id, ignore_errors=True)

    def finalize(self, upload_id: str) -> BundleIndex:
        """Verify the upload against its index and keep it under its content hash."""
        staging = self._staging(upload_id)
        index = _read_index(staging)
        files = staging / FILES_DIR
        problems = file_problems(index, files)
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
        sync_tree(staging)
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
        return load_file(
            RunManifest,
            self._inputs(content_sha256) / MANIFEST_FILE,
            f"the manifest under {content_sha256}",
            DamagedManifestError,
        )

    def input_file(self, content_sha256: str, path: str) -> Path:
        index = self.index(content_sha256)
        if all(entry.path != path for entry in index.files):
            raise StoreError(f"{path} is not among the inputs {content_sha256}")
        return self._inputs(content_sha256) / FILES_DIR / path

    def existing(self, key: str, content_sha256: str) -> RunRecord | None:
        """The run this key already queued, if it has one. The content must be the same."""
        claim = self._claim(key)
        if claim is None:
            return None
        self._require_same_content(claim, content_sha256)
        return self.run(claim.run_id) if self._written(claim) else None

    def submit(
        self, index: BundleIndex, manifest: RunManifest, key: str, actor: Actor, now: datetime
    ) -> Submission:
        """Queue a run from verified inputs. A key names one run for as long as the store lives."""
        content = index.content_sha256
        claim = self._take(Claim(key=key, content_sha256=content, run_id=str(uuid4())))
        self._require_same_content(claim, content)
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

    def run(self, run_id: str) -> RunRecord:
        directory = self._run_directory(run_id)
        return load_file(RunRecord, directory / RUN_RECORD_FILE, f"the record of run {run_id}")

    def runs_by_id(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        found: dict[str, RunRecord] = {}
        for run_id in dict.fromkeys(run_ids):
            try:
                found[run_id] = self.run(run_id)
            except (UnknownRunError, DamagedRecordError, OSError, ValueError):
                continue
        return found

    def runs(self, limit: int = 50, before: str | None = None) -> RunPage:
        """Runs newest first by submission time, `limit` at a time."""
        check_limit(limit)
        found = sorted(
            ((sort_key(record), record) for record in self._all_runs()),
            key=lambda item: item[0],
            reverse=True,
        )
        if before is not None:
            after = decode_cursor(before, _CURSOR_FIELDS)["k"]
            sort_key_run_id(after)
            found = [item for item in found if item[0] < after]
        page = found[:limit]
        more = len(found) > limit
        cursor = encode_cursor({"k": page[-1][0]}) if more else None
        return RunPage(runs=tuple(record for _, record in page), next=cursor)

    def events(self, run_id: str) -> tuple[Event, ...]:
        return tuple(journal.read_events(self._run_directory(run_id)))

    def create(self, record: TaskRecord | AttemptRecord) -> None:
        """Write a new task or attempt record. One that exists already is an error."""
        path = self._record_path(record)
        with self._locked(record.run_id):
            journal.recover(self._run_directory(record.run_id))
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

        The move is written ahead, so an interrupted one is finished by `recover`.
        """
        path = self._record_path(record)
        with self._locked(record.run_id):
            directory = self._run_directory(record.run_id)
            journal.recover(directory)
            stored = type(record).model_validate_json(path.read_text("utf-8"))
            moved, event = advance(
                record,
                target,
                stored_version=stored.version,
                stored=stored,
                actor=actor,
                at=at,
                event_id=uuid4(),
                rationale=rationale,
                evidence=evidence,
            )
            journal.write_pending(path.parent, moved, event)
            journal.append_event(directory, event)
            journal.replace_record(path, moved)
            journal.clear(path.parent)
        return moved

    def tasks(self, run_id: str) -> tuple[TaskRecord, ...]:
        paths = sorted((self._run_directory(run_id) / "tasks").glob("*/task.json"))
        return tuple(load_file(TaskRecord, path, "a task record") for path in paths)

    def attempts(self, run_id: str, task_id: str) -> tuple[AttemptRecord, ...]:
        directory = self._run_directory(run_id) / "tasks" / task_id / "attempts"
        found = (
            load_file(AttemptRecord, path, "an attempt record")
            for path in directory.glob("*/attempt.json")
        )
        return tuple(sorted(found, key=lambda attempt: attempt.number))

    def attempts_by_task(
        self, run_id: str, task_ids: Sequence[str]
    ) -> dict[str, tuple[AttemptRecord, ...]]:
        return {task_id: self.attempts(run_id, task_id) for task_id in task_ids}

    def candidate(self, run_id: str) -> CandidateRecord | None:
        try:
            text = (self._run_directory(run_id) / CANDIDATE_FILE).read_text("utf-8")
        except FileNotFoundError:
            return None
        return load_record(CandidateRecord, text, "a candidate record")

    def save_candidate(self, record: CandidateRecord) -> None:
        with self._locked(record.run_id):
            _replace(self._run_directory(record.run_id) / CANDIDATE_FILE, _dump(record))

    def request_publish(self, run: RunRecord, actor: Actor, at: datetime) -> Requested:
        with self._locked(run.run_id):
            directory = self._run_directory(run.run_id)
            journal.recover(directory)
            stored = RunRecord.model_validate_json((directory / RUN_RECORD_FILE).read_text("utf-8"))
            requested = decide(stored, run, self._request(run.run_id), actor, at)
            if requested.created:
                _replace(directory / PUBLISH_REQUEST_FILE, _dump(requested.request))
        return requested

    def publish_request(self, run_id: str) -> PublishRequest | None:
        return self._request(run_id)

    def fail_publish(self, request: PublishRequest, problem: str, at: datetime) -> PublishRequest:
        with self._locked(request.run_id):
            failed = failure(self._request(request.run_id), request, problem, at)
            _replace(self._run_directory(request.run_id) / PUBLISH_REQUEST_FILE, _dump(failed))
        return failed

    def _request(self, run_id: str) -> PublishRequest | None:
        try:
            text = (self._run_directory(run_id) / PUBLISH_REQUEST_FILE).read_text("utf-8")
        except FileNotFoundError:
            return None
        return PublishRequest.model_validate_json(text)

    def ask(self, questions: Sequence[Question]) -> None:
        if questions:
            run_id = one_run(questions)
            with self._locked(run_id):
                local_questions.write_absent(self._run_directory(run_id), questions)

    def question(self, run_id: str, question_id: str) -> Question | None:
        return local_questions.read_one(self._run_directory(run_id), question_id)

    def questions(self, run_id: str) -> tuple[Question, ...]:
        return local_questions.scan(self._run_directory(run_id))[0]

    def damaged_questions(self, run_id: str) -> tuple[str, ...]:
        return local_questions.scan(self._run_directory(run_id))[1]

    def pending_questions(self, limit: int = 50, before: str | None = None) -> QuestionPage:
        pending: list[Question] = []
        damaged: list[tuple[str, str]] = []
        for run in self._all_runs():
            found, bad = local_questions.scan(self._run_directory(run.run_id))
            pending += [question for question in found if question.pending]
            damaged += [(run.run_id, question_id) for question_id in bad]
        return local_questions.page(pending, damaged, limit, before)

    def answer_question(
        self, question: Question, answer: str, actor: Actor, at: datetime
    ) -> Question:
        with self._locked(question.run_id):
            directory = self._run_directory(question.run_id)
            held = local_questions.read_one(directory, question.question_id)
            moved = answered(held, question, answer, actor, at)
            local_questions.write(directory, moved)
        return moved

    def give_hint(self, hint: Hint) -> None:
        with self._locked(hint.run_id):
            self.run(hint.run_id)
            local_hints.write(self._run_directory(hint.run_id), hint)

    def hints(self, run_id: str) -> tuple[Hint, ...]:
        self.run(run_id)
        return local_hints.scan(self._run_directory(run_id))

    def deliver_hint(self, hint: Hint, attempt_id: str, at: datetime) -> Hint | None:
        with self._locked(hint.run_id):
            directory = self._run_directory(hint.run_id)
            moved = delivered(
                local_hints.read_one(directory, hint.hint_id), hint.hint_id, attempt_id, at
            )
            if moved is not None:
                local_hints.write(directory, moved)
        return moved

    def save_live(self, status: LiveStatus) -> None:
        local_live.write(self._run_directory(status.run_id), status)

    def live(self, run_id: str) -> tuple[LiveStatus, ...]:
        return self.hints_and_live(run_id)[1]

    def hints_and_live(self, run_id: str) -> tuple[tuple[Hint, ...], tuple[LiveStatus, ...]]:
        return self.hints(run_id), local_live.scan(self._run_directory(run_id))

    def live_under_way(self, run_ids: Sequence[str]) -> dict[str, tuple[LiveStatus, ...]]:
        return {run_id: self._under_way(run_id) for run_id in run_ids}

    def _under_way(self, run_id: str) -> tuple[LiveStatus, ...]:
        found: list[LiveStatus] = []
        for status in local_live.scan(self._run_directory(run_id)):
            if status.step is LiveStep.FINISHED:
                continue
            try:
                attempts = self.attempts(run_id, status.task_id)
            except DamagedRecordError:
                continue
            if any(a.number == status.attempt and a.state in UNDER_WAY for a in attempts):
                found.append(status)
        return tuple(found)

    def save_advice(self, advice: AdviceRecord) -> bool:
        with self._locked(advice.run_id):
            return local_advice.write_once(self._run_directory(advice.run_id), advice)

    def advice(self, run_id: str) -> AdviceRecord | None:
        return local_advice.read(self._run_directory(run_id))

    def save_breaker(self, record: BreakerRecord) -> bool:
        with self._locked(record.run_id):
            return local_breaker.write_once(self._run_directory(record.run_id), record)

    def breaker(self, run_id: str) -> BreakerRecord | None:
        return local_breaker.read(self._run_directory(run_id))

    def take_ask(self, owner: str, day: str, limit: int) -> int | None:
        return local_asks.take(self, owner, day, limit)

    def add_ask_cost(self, owner: str, day: str, cost_nanos: int) -> None:
        local_asks.add_cost(self, owner, day, cost_nanos)

    def save_summary(self, summary: RunSummary) -> None:
        with self._locked(summary.run_id):
            _replace(self._run_directory(summary.run_id) / SUMMARY_FILE, _dump(summary))

    def summaries(self, run_ids: Sequence[str]) -> dict[str, RunSummary]:
        found: dict[str, RunSummary] = {}
        for run_id in run_ids:
            try:
                text = (self._run_directory(run_id) / SUMMARY_FILE).read_text("utf-8")
                found[run_id] = RunSummary.model_validate_json(text)
            except (UnknownRunError, DamagedRecordError, OSError, ValueError):
                continue
        return found

    def _record_path(self, record: RunRecord | TaskRecord | AttemptRecord) -> Path:
        directory = self._run_directory(record.run_id)
        if isinstance(record, RunRecord):
            return directory / RUN_RECORD_FILE
        task = directory / "tasks" / record.task_id
        if isinstance(record, TaskRecord):
            return task / "task.json"
        return task / "attempts" / str(record.number) / "attempt.json"

    def _locked(self, run_id: str) -> contextlib.AbstractContextManager[None]:
        return run_lock(self._run_directory(run_id))

    def _staging(self, upload_id: str) -> Path:
        staging = self.root / "uploads" / upload_id
        if not UPLOAD_ID.fullmatch(upload_id) or not staging.is_dir():
            raise UnknownUploadError(f"no upload {upload_id}")
        return staging

    def _inputs(self, content_sha256: str) -> Path:
        directory = self.root / "inputs" / content_sha256
        if not CONTENT_HASH.fullmatch(content_sha256) or not directory.is_dir():
            raise UnknownInputsError(f"no inputs {content_sha256}")
        return directory

    def _run_directory(self, run_id: str) -> Path:
        directory = self.root / "runs" / run_id
        if not RUN_PATTERN.fullmatch(run_id) or not directory.is_dir():
            raise UnknownRunError(f"no run {run_id}")
        return directory

    def _all_runs(self) -> Iterator[RunRecord]:
        runs = self.root / "runs"
        for directory in runs.glob("*") if runs.is_dir() else ():
            if RUN_PATTERN.fullmatch(directory.name) and directory.is_dir():
                try:
                    yield self.run(directory.name)
                except ValueError as error:
                    raise StoreError(f"the record of run {directory.name} is damaged") from error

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
        raise IdempotencyConflictError(conflict_message(claim, self._written(claim)))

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
