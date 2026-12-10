"""A digest of each evidence object, kept in the table beside the records and proven by ETag.

The objects in the bucket stay the only truth. A reader lists the keys with their ETags, uses a
digest only where the key and the ETag both match, and reads the rest from the bucket. A digest is
filed under the ETag of the GET that produced it, so an object overwritten after the listing can
never leave old figures under a new ETag. Whatever cannot be read, parsed or written is read from
the bucket as if there were no digests.

Layout: partition `EVDIGEST`, sort key `<run id>#<chunk>`, one JSON document per item holding a
version and the run's entries in key order, split so an item stays near CHUNK_BYTES.
"""

import contextvars
import json
import logging
import threading
import time
from collections.abc import Generator, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeout
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from relay_store.budget import clip
from relay_store.dynamo_io import read
from relay_store.dynamo_items import Item, require_fits, s
from relay_store.evidence import FAILED, UNAVAILABLE, Found
from relay_store.evidence_s3 import S3Evidence
from relay_store.metering import Meter, meter_of

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient

LOG = logging.getLogger("relay_store.digest")
PARTITION = "EVDIGEST"
CHUNK_BYTES = 100_000
MAX_CHUNKS = 999
MAX_DOCUMENT_BYTES = 3 * CHUNK_BYTES
LOAD_SECONDS = 1.5
WRITE_SECONDS = 1.0
_WRITERS = ThreadPoolExecutor(4, thread_name_prefix="digest")
_LOADERS = ThreadPoolExecutor(4, thread_name_prefix="digest-load")
_FLAGGERS = ThreadPoolExecutor(8, thread_name_prefix="digest-flag")
FORMAT = 2

Key = tuple[str, str, str]


class Stamped(BaseModel):
    """One object's meter and the ETag of the bytes it was made from.

    `x` is whether the attempt ended accepted. It is filed only once the attempt is in a state it
    cannot leave, and it belongs to the attempt, not to the bytes, so a new ETag keeps it."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    t: str = Field(max_length=63)
    a: str = Field(max_length=73)
    e: str = Field(min_length=1, max_length=80)
    m: Meter
    x: bool | None = None


# Raise FORMAT when a change alters what `meter_of` returns for an object or what a digest holds;
# record the results in tests/support/meter_results.json again and pin the new schemas in
# tests/test_evidence_digest.py. Nothing else changes the version, so a deploy keeps the digests.
VERSION = str(FORMAT)


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    v: str
    e: list[Stamped]


class Seen(NamedTuple):
    """An object known from a digest or from the read that just filed it."""

    run_id: str
    task_id: str
    attempt_id: str
    meter: Meter
    accepted: bool | None = None


class Loaded(NamedTuple):
    entries: dict[str, dict[tuple[str, str], Stamped]]
    chunks: dict[str, set[int]]
    failed: bool = False


class DigestStore(Protocol):
    def load(self, run_id: str | None) -> Loaded:
        """The valid entries of one run or of every run, and the chunk numbers held for each.
        Never raises: what cannot be read is reported as `failed`."""

    def save(
        self, run_id: str, documents: list[str], extra: set[int], stop: threading.Event
    ) -> None:
        """Hold `documents` as the run's chunks 0, 1, ... and drop the chunk numbers in `extra`.
        `stop` is checked before every write; once it is set the save raises TimeoutError and
        writes nothing more."""

    def flag(self, flags: Mapping[str, Mapping[tuple[str, str], bool]], until: float) -> None:
        """Set `x` on the entries that have none, from `flags` by run, then task and attempt id,
        until `until` on the monotonic clock, when it raises TimeoutError. A chunk that changed
        since it was read is left as the other writer made it."""


def encode(entries: list[Stamped]) -> list[str]:
    """The entries, in order, as documents of about CHUNK_BYTES each."""
    documents: list[str] = []
    batch: list[str] = []
    size = 0
    for entry in entries:
        text = entry.model_dump_json(exclude_defaults=True)
        if batch and size + len(text) > CHUNK_BYTES:
            documents.append(_document(batch))
            batch, size = [], 0
        batch.append(text)
        size += len(text) + 1
    if batch:
        documents.append(_document(batch))
    return documents


def _document(parts: list[str]) -> str:
    return f'{{"v":{json.dumps(VERSION)},"e":[{",".join(parts)}]}}'


def sort_key(run_id: str, chunk: int) -> str:
    return f"{run_id}#{chunk:03d}"


class DynamoDigests:
    """`DigestStore` in the records table."""

    def __init__(self, table: str, client: "DynamoDBClient") -> None:
        self.table = table
        self.client = client

    def load(self, run_id: str | None) -> Loaded:
        """Bounded to LOAD_SECONDS of wall time, a call in flight included."""
        wait_for = max(0.0, clip(time.monotonic() + LOAD_SECONDS) - time.monotonic())
        job = _LOADERS.submit(contextvars.copy_context().run, self._load, run_id)
        try:
            return job.result(timeout=wait_for)
        except FutureTimeout:
            job.cancel()
            LOG.warning("evidence digests could not be read (Timeout)")
            return Loaded({}, {}, True)

    def _load(self, run_id: str | None) -> Loaded:
        entries: dict[str, dict[tuple[str, str], Stamped]] = {}
        chunks: dict[str, set[int]] = {}
        try:
            for item in self._items(run_id):
                run, _, number = item["sk"]["S"].partition("#")
                if not number.isdigit():
                    continue
                chunks.setdefault(run, set()).add(int(number))
                for entry in _entries(item):
                    entries.setdefault(run, {})[entry.t, entry.a] = entry
        except Exception as error:
            LOG.warning("evidence digests could not be read (%s)", type(error).__name__)
            return Loaded({}, {}, True)
        return Loaded(entries, chunks)

    def _items(self, run_id: str | None) -> Iterator[Item]:
        deadline = clip(time.monotonic() + LOAD_SECONDS)
        values: Item = {":p": s(PARTITION)}
        condition = "#p = :p"
        names = {"#p": "pk"}
        if run_id:
            condition += " AND begins_with(#s, :r)"
            values[":r"] = s(f"{run_id}#")
            names["#s"] = "sk"
        start: Item | None = None
        while True:
            page: dict[str, Any] = {
                "TableName": self.table,
                "ConsistentRead": True,
                "KeyConditionExpression": condition,
                "ExpressionAttributeNames": names,
                "ExpressionAttributeValues": values,
            }
            if start:
                page["ExclusiveStartKey"] = start
            response = read(deadline, lambda page=page: self.client.query(**page))  # type: ignore[misc]
            yield from response["Items"]
            start = response.get("LastEvaluatedKey")
            if not start:
                return

    def save(
        self, run_id: str, documents: list[str], extra: set[int], stop: threading.Event
    ) -> None:
        for number, text in enumerate(documents):
            if stop.is_set():
                raise TimeoutError
            item: Item = {"pk": s(PARTITION), "sk": s(sort_key(run_id, number)), "digest": s(text)}
            require_fits(item)
            self.client.put_item(TableName=self.table, Item=item)
        for number in sorted(extra):
            if stop.is_set():
                raise TimeoutError
            key = {"pk": s(PARTITION), "sk": s(sort_key(run_id, number))}
            self.client.delete_item(TableName=self.table, Key=key)

    def flag(self, flags: Mapping[str, Mapping[tuple[str, str], bool]], until: float) -> None:
        context = contextvars.copy_context()
        jobs = [
            _FLAGGERS.submit(context.copy().run, self._flag_run, run, flags[run], until)
            for run in sorted(flags)
        ]
        errors: list[Exception] = []
        for job in jobs:
            try:
                job.result()
            except Exception as error:
                LOG.warning("attempt flags were not filed for a run (%s)", type(error).__name__)
                errors.append(error)
        if errors:
            raise errors[0]

    def _flag_run(self, run: str, flags: Mapping[tuple[str, str], bool], until: float) -> None:
        if time.monotonic() >= until:
            raise TimeoutError
        for item in self._items(run):
            text = _flagged(item, flags)
            if text is None:
                continue
            if time.monotonic() >= until:
                raise TimeoutError
            put: Item = {"pk": item["pk"], "sk": item["sk"], "digest": s(text)}
            require_fits(put)
            try:
                self.client.put_item(
                    TableName=self.table,
                    Item=put,
                    ConditionExpression="#d = :old",
                    ExpressionAttributeNames={"#d": "digest"},
                    ExpressionAttributeValues={":old": item["digest"]},
                )
            except self.client.exceptions.ConditionalCheckFailedException:
                continue


def _flagged(item: Item, flags: Mapping[tuple[str, str], bool]) -> str | None:
    """The chunk's document with `flags` set on the entries that have none, None if no entry
    changes."""
    entries = _entries(item)
    flagged = [
        entry.model_copy(update={"x": flags[entry.t, entry.a]})
        if entry.x is None and (entry.t, entry.a) in flags
        else entry
        for entry in entries
    ]
    if flagged == entries:
        return None
    return _document([entry.model_dump_json(exclude_defaults=True) for entry in flagged])


def _entries(item: Item) -> list[Stamped]:
    text = item.get("digest", {}).get("S")
    if not isinstance(text, str) or len(text) > MAX_DOCUMENT_BYTES:
        return []
    try:
        loose = json.loads(text)
        if not isinstance(loose, dict) or loose.get("v") != VERSION:
            return []
        return Document.model_validate(loose).e
    except (ValueError, RecursionError, ValidationError):
        return []


class DigestedEvidence:
    """Evidence read through the digests, writing back what it had to read."""

    def __init__(self, evidence: S3Evidence, digests: DigestStore) -> None:
        self.evidence = evidence
        self.digests = digests

    def file_flags(self, flags: Mapping[str, Mapping[tuple[str, str], bool]]) -> None:
        """File what the attempt records say of attempts that can no longer change state: `flags`
        by run, then task and attempt id. It is bounded by WRITE_SECONDS and never raises."""
        until = clip(time.monotonic() + WRITE_SECONDS)
        if not flags or time.monotonic() >= until:
            return
        job = _WRITERS.submit(contextvars.copy_context().run, self.digests.flag, flags, until)
        try:
            job.result(timeout=max(0.0, until - time.monotonic()))
        except FutureTimeout:
            job.cancel()
            LOG.warning("attempt flags were not filed (Timeout)")
        except Exception as error:
            LOG.warning("attempt flags were not filed (%s)", type(error).__name__)

    def read(self, run_id: str | None = None) -> Generator[Found | Seen]:
        """Every evidence object of one run or of every run, in key order: a `Seen` for one with
        a meter, otherwise its `Found`, as the plain read would give it. A run's digests are filed
        as soon as its last object has been given out, so a read that stops partway leaves its
        finished runs behind. Nothing is filed for a run that has an object that could not be read,
        and the filing of one read waits at most WRITE_SECONDS once the read is done."""
        loaded = self.digests.load(run_id)

        def hit(run: str, task: str, attempt: str, etag: str) -> Seen | None:
            known = loaded.entries.get(run, {}).get((task, attempt))
            return Seen(run, task, attempt, known.m, known.x) if known and known.e == etag else None

        filing = _Filing(self.digests, loaded)
        try:
            for item in self.evidence.read_with(run_id, hit):
                if isinstance(item, Seen):
                    known = loaded.entries[item.run_id][item.task_id, item.attempt_id]
                    filing.add(item.run_id, item.task_id, item.attempt_id, known)
                    yield item
                    continue
                found = item.found
                data = found.data
                meter = None if data is None or not item.etag else meter_of(data)
                if data is None or meter is None:
                    filing.note(found)
                    yield found
                    continue
                task, attempt = str(data["task_id"]), str(data["attempt_id"])
                prior = loaded.entries.get(found.run_id, {}).get((task, attempt))
                stamped = Stamped(
                    t=task,
                    a=attempt,
                    e=item.etag or "",
                    m=meter,
                    x=None if prior is None else prior.x,
                )
                filing.add(found.run_id, task, attempt, stamped)
                yield Seen(found.run_id, task, attempt, meter, stamped.x)
            filing.finish()
        finally:
            filing.settle()


class _Filing:
    """The entries of the run being read, filed when the read moves to the next run."""

    def __init__(self, digests: DigestStore, loaded: Loaded) -> None:
        self.digests = digests
        self.loaded = loaded
        self.run: str | None = None
        self.entries: dict[tuple[str, str], Stamped] = {}
        self.unread = loaded.failed
        self.seen: set[str] = set()
        self.unplaced = False
        self.jobs: list[Future[None]] = []
        self.closed = threading.Event()

    def _enter(self, run: str) -> None:
        if run != self.run:
            self._file()
            self.run, self.entries, self.unread = run, {}, self.loaded.failed
            self.seen.add(run)

    def add(self, run: str, task: str, attempt: str, entry: Stamped) -> None:
        self._enter(run)
        self.entries[task, attempt] = entry

    def note(self, found: Found) -> None:
        """An object that was not filed. One that could not be read keeps its run as it is held, and
        one of no known run, such as a failed listing, keeps every run from being dropped."""
        if found.run_id:
            self._enter(found.run_id)
        if found.reason in (UNAVAILABLE, FAILED):
            self.unread = True
            self.unplaced = self.unplaced or not found.run_id

    def finish(self) -> None:
        """The read is complete: file the last run, and drop the runs whose objects are gone."""
        self._file()
        if self.loaded.failed or self.unplaced:
            return
        for run in sorted({*self.loaded.entries, *self.loaded.chunks} - self.seen):
            self.run, self.entries, self.unread = run, {}, False
            self._file()

    def _file(self) -> None:
        run = self.run
        if run is None or self.unread:
            return
        held = {key: (entry.e, entry.x) for key, entry in self.loaded.entries.get(run, {}).items()}
        old = self.loaded.chunks.get(run, set())
        documents = encode([self.entries[key] for key in sorted(self.entries)])
        if len(documents) > MAX_CHUNKS:
            documents = []
        same = held == {key: (entry.e, entry.x) for key, entry in self.entries.items()}
        if same and old == set(range(len(documents))):
            return
        extra = old - set(range(len(documents)))
        self.jobs.append(
            _WRITERS.submit(contextvars.copy_context().run, self._save, run, documents, extra)
        )

    def _save(self, run: str, documents: list[str], extra: set[int]) -> None:
        if self.closed.is_set():
            raise TimeoutError
        self.digests.save(run, documents, extra, self.closed)

    def settle(self) -> None:
        """Wait for the writes started, at most WRITE_SECONDS from now, and log one line for those
        that failed. The writes run while the objects are read, so most are done by then."""
        if not self.jobs:
            return
        end = clip(time.monotonic() + WRITE_SECONDS)
        done, late = wait(self.jobs, timeout=max(0.0, end - time.monotonic()))
        self.closed.set()
        for job in late:
            job.cancel()
        failed = [job.exception() for job in done if job.exception()]
        if failed or late:
            kinds = sorted({type(error).__name__ for error in failed} or {"Timeout"})
            LOG.warning(
                "evidence digests were not written for %d of %d runs (%s)",
                len(failed) + len(late),
                len(self.jobs),
                ", ".join(kinds),
            )
