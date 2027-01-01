"""The record operations the file store and the DynamoDB store both implement."""

import base64
import binascii
import json
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from relay_domain.advice import AdviceRecord
from relay_domain.breaker import BreakerRecord
from relay_domain.bundle import BundleIndex
from relay_domain.events import Actor, Event
from relay_domain.hints import Hint
from relay_domain.identifiers import RUN_ID_PATTERN
from relay_domain.manifest import RunManifest
from relay_domain.progress import LiveStatus
from relay_domain.publishing import PublishRequest
from relay_domain.questions import Question
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import AttemptRecord, CandidateRecord, TaskRecord
from relay_store.errors import InvalidCursorError, UnknownRunError
from relay_store.publish_requests import Requested

MIN_PREFIX = 8
LIST_LIMIT_MAX = 200
_RUN_REFERENCE = re.compile(RUN_ID_PATTERN)
_SORT_KEY = re.compile(
    r"(?P<time>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z)#(?P<id>" + RUN_ID_PATTERN[1:-1] + ")"
)
_CURSOR_LIMIT = 2048
_FORGED = "the cursor is not one this store gave out"


@dataclass(frozen=True)
class Submission:
    run: RunRecord
    created: bool


@dataclass(frozen=True)
class RunPage:
    """Runs newest first. `next` goes back to `runs` as `before`; None means the last page.

    `damaged` names the runs on the page whose record does not load; the store lists the rest.
    """

    runs: tuple[RunRecord, ...]
    next: str | None
    damaged: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuestionPage:
    """Pending questions oldest first. `next` goes back as `before`; None means the last page.

    `damaged` names the (run id, question id) of stored questions that did not load and are
    left out.
    """

    questions: tuple[Question, ...]
    next: str | None
    damaged: tuple[tuple[str, str], ...] = ()


class Records(Protocol):
    """Runs, tasks, attempts, the candidate, summaries, and events.

    `run` takes a full run id; `resolve` turns what a person typed into one.
    The DynamoDB store refuses attempt numbers over 999999; the file store does not.
    `summaries` returns the summaries the given runs have, and leaves out the rest.
    A question is stored once and answered once; nothing else changes it.
    """

    def existing(self, key: str, content_sha256: str) -> RunRecord | None: ...

    def submit(
        self, index: BundleIndex, manifest: RunManifest, key: str, actor: Actor, now: datetime
    ) -> Submission: ...

    def run(self, run_id: str, /) -> RunRecord: ...

    def runs(self, limit: int = 50, before: str | None = None) -> RunPage: ...

    def runs_by_id(self, run_ids: Sequence[str]) -> dict[str, RunRecord]:
        """The runs of the given ids, read together; an id with no run is left out."""
        ...

    def events(self, run_id: str) -> tuple[Event, ...]: ...

    def create(self, record: TaskRecord | AttemptRecord) -> None: ...

    def advance[R: (RunRecord, TaskRecord, AttemptRecord)](
        self,
        record: R,
        target: RunState | TaskState | AttemptState,
        *,
        actor: Actor,
        at: datetime,
        rationale: str,
        evidence: tuple[str, ...] = (),
    ) -> R: ...

    def tasks(self, run_id: str) -> tuple[TaskRecord, ...]: ...

    def attempts(self, run_id: str, task_id: str) -> tuple[AttemptRecord, ...]: ...

    def attempts_by_task(
        self, run_id: str, task_ids: Sequence[str]
    ) -> dict[str, tuple[AttemptRecord, ...]]:
        """What `attempts` gives for each of `task_ids`, in that order, read together."""
        ...

    def candidate(self, run_id: str) -> CandidateRecord | None: ...

    def save_candidate(self, record: CandidateRecord) -> None: ...

    def request_publish(self, run: RunRecord, actor: Actor, at: datetime) -> Requested:
        """Record that the owner asked to publish `run`, the record the caller just read.

        Raises StaleVersionError if the stored run moved since, and NotPublishingError if it is
        not publishing. A pending request made at this run version is returned unchanged; a failed
        one, and a pending one made at another run version, are replaced.
        """
        ...

    def publish_request(self, run_id: str) -> PublishRequest | None: ...

    def fail_publish(self, request: PublishRequest, problem: str, at: datetime) -> PublishRequest:
        """Mark `request`, the one just read, as failed with one sentence.

        A request replaced since is returned as it is now, untouched.
        """
        ...

    def ask(self, questions: Sequence[Question]) -> None:
        """Store the questions of one run that are not stored yet, in one write.

        One whose id is stored already is left as it is, so a repeated call changes nothing.
        Raises UnknownRunError if the run does not exist.
        """
        ...

    def question(self, run_id: str, question_id: str) -> Question | None:
        """One question of the run, or None if it has none by that id.

        Raises StoreError if the stored question does not load.
        """
        ...

    def questions(self, run_id: str) -> tuple[Question, ...]:
        """Every question of the run, answered or not, oldest first."""
        ...

    def damaged_questions(self, run_id: str) -> tuple[str, ...]:
        """The ids of the run's stored questions that do not load, which `questions` skips."""
        ...

    def pending_questions(self, limit: int = 50, before: str | None = None) -> QuestionPage:
        """Questions still waiting for an answer, across runs, oldest first.

        The DynamoDB store reads an index that is eventually consistent, so a question asked or
        answered a moment ago may not show yet.
        """
        ...

    def answer_question(
        self, question: Question, answer: str, actor: Actor, at: datetime
    ) -> Question:
        """Answer `question`, the record the caller just read.

        Raises AlreadyAnsweredError if the stored one is answered, StaleVersionError if its
        version differs from the one read, and UnknownQuestionError if there is none.
        """
        ...

    def give_hint(self, hint: Hint) -> None:
        """Store a hint of a run that exists. Raises UnknownRunError if the run does not."""
        ...

    def hints(self, run_id: str) -> tuple[Hint, ...]:
        """Every hint of the run that loads, delivered or not, oldest first."""
        ...

    def deliver_hint(self, hint: Hint, attempt_id: str, at: datetime) -> Hint | None:
        """Mark `hint` as delivered to the attempt, and return it so marked.

        Returns None and changes nothing if it was delivered already, so of two callers that
        deliver the same hint one gets it. Raises UnknownHintError if there is none.
        """
        ...

    def save_live(self, status: LiveStatus) -> None:
        """Replace what is held about the task's running attempt. The run is not checked."""
        ...

    def hints_and_live(self, run_id: str) -> tuple[tuple[Hint, ...], tuple[LiveStatus, ...]]:
        """What `hints` and `live` give, read together."""
        ...

    def live(self, run_id: str) -> tuple[LiveStatus, ...]:
        """The run's live records that load, finished ones too, by task."""
        ...

    def live_under_way(self, run_ids: Sequence[str]) -> dict[str, tuple[LiveStatus, ...]]:
        """For each of `run_ids`, the live records of attempts still claimed or running,
        finished ones too: until the attempt moves, nothing else holds its spend."""
        ...

    def save_advice(self, advice: AdviceRecord) -> bool:
        """Store the routing advice of a run that exists, once.

        Returns False and changes nothing if the run has advice already. Raises UnknownRunError
        if the run does not exist.
        """
        ...

    def advice(self, run_id: str) -> AdviceRecord | None:
        """The run's routing advice, or None if it has none.

        Raises DamagedAdviceError if the stored record does not load.
        """
        ...

    def save_breaker(self, record: BreakerRecord) -> bool:
        """Store what the breaker found for a run that exists, once.

        Returns False and changes nothing if the run has a record already. Raises
        UnknownRunError if the run does not exist.
        """
        ...

    def breaker(self, run_id: str) -> BreakerRecord | None:
        """The run's breaker record, or None if it has none.

        Raises DamagedBreakerError if the stored record does not load.
        """
        ...

    def take_ask(self, owner: str, day: str, limit: int) -> int | None:
        """Count one paid ask for `owner` on the UTC `day`, and return how many that makes, unless
        `limit` are counted already, which returns None and counts nothing."""
        ...

    def add_ask_cost(self, owner: str, day: str, cost_nanos: int) -> None:
        """Add what a counted ask cost to the owner's total for the day."""
        ...

    def save_summary(self, summary: RunSummary) -> None: ...

    def summaries(self, run_ids: Sequence[str]) -> dict[str, RunSummary]: ...


def resolve(records: Records, reference: str) -> str:
    """The id of the run `reference` names: an exact id, or a unique prefix of 8 or more.

    An exact id is read directly, so a run just submitted resolves before any listing sees it.
    """
    try:
        return records.run(reference).run_id
    except UnknownRunError:
        pass
    unread: list[str] = []
    readable = [run.run_id for run in every_run(records, unread.append)]
    return choose(reference, [*readable, *unread])


def choose(reference: str, run_ids: Iterable[str]) -> str:
    """The one of `run_ids` that `reference` names as an id prefix, or UnknownRunError."""
    if not _RUN_REFERENCE.fullmatch(reference):
        raise UnknownRunError(
            f"no run {reference}; give a full run id or the first {MIN_PREFIX} or more characters"
        )
    found = sorted(run_id for run_id in run_ids if run_id.startswith(reference))
    if not found:
        raise UnknownRunError(f"no run {reference}")
    if len(found) > 1:
        shown = ", ".join(found[:5]) + (", ..." if len(found) > 5 else "")
        raise UnknownRunError(
            f"{reference} matches {len(found)} runs: {shown}; give more of the id"
        )
    return found[0]


def every_run(
    records: Records, skipped: Callable[[str], object] | None = None
) -> Iterator[RunRecord]:
    """Every run whose record loads. Each run whose record does not is passed to `skipped`."""
    before = None
    while True:
        page = records.runs(LIST_LIMIT_MAX, before)
        yield from page.runs
        for run_id in page.damaged:
            if skipped is not None:
                skipped(run_id)
        if page.next is None:
            return
        before = page.next


def sort_key(record: RunRecord) -> str:
    """Where a run sits in the listing: its submission time, then its id."""
    stamp = record.submitted_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return f"{stamp}#{record.run_id}"


def sort_key_run_id(key: str) -> str:
    """The run id a listing position names. A position that is not one raises."""
    found = _SORT_KEY.fullmatch(key)
    if found is None:
        raise InvalidCursorError(_FORGED)
    return found["id"]


def check_limit(limit: int) -> int:
    if not 1 <= limit <= LIST_LIMIT_MAX:
        raise ValueError(f"limit is 1 to {LIST_LIMIT_MAX}")
    return limit


def encode_cursor(position: dict[str, str]) -> str:
    return base64.urlsafe_b64encode(json.dumps(position, sort_keys=True).encode()).decode()


def decode_cursor(cursor: str, names: frozenset[str]) -> dict[str, str]:
    """The position a cursor holds, if it holds exactly the string fields in `names`."""
    try:
        if len(cursor) > _CURSOR_LIMIT:
            raise ValueError
        position = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except (ValueError, binascii.Error):
        raise InvalidCursorError(_FORGED) from None
    valid = isinstance(position, dict) and set(position) == names
    if not valid or not all(isinstance(value, str) for value in position.values()):
        raise InvalidCursorError(_FORGED)
    return dict(position)
