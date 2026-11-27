"""Building a summary: what it says holds a run up, what it counts, and what it does when evidence fails."""

import json
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, make_attempt, make_task, move, submit_run
from relay_domain.evidence import Evidence
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import TaskRecord
from relay_store.errors import StoreUnavailableError
from relay_store.evidence import UNAVAILABLE, FileEvidence, Found
from relay_store.local import LocalStore
from relay_store.summary import blocker, refresh, summarise
from relay_store.tally import Tally


def task(name: str, state: TaskState, reason: str = "", minutes: int = 0) -> TaskRecord:
    return TaskRecord(
        schema_version="1.0",
        run_id="run-0001",
        task_id=name,
        input_revision="a" * 64,
        state=state,
        version=1,
        blocker=reason,
        updated_at=T0 + timedelta(minutes=minutes),
    )


def say(state: RunState, tasks: list[TaskRecord], rationale: str | None = None) -> str | None:
    return blocker(state, tasks, lambda: rationale)


def test_blocked_and_failed_tasks_are_named_apart_with_the_latest_reason() -> None:
    tasks = [
        task("api", TaskState.BLOCKED, "needs the owner", 1),
        task("cli", TaskState.FAILED, "ran out of retries", 3),
        task("parse", TaskState.FAILED, "gave up", 2),
        task("guide", TaskState.ACCEPTED),
    ]
    assert say(RunState.NEEDS_INPUT, tasks) == (
        "blocked: api; failed: cli, parse, latest reason: ran out of retries"
    )


def test_a_group_names_three_tasks_and_counts_the_rest() -> None:
    tasks = [task(f"t{n}", TaskState.BLOCKED, "why", n) for n in range(7)]
    sentence = say(RunState.NEEDS_INPUT, tasks)
    assert sentence == "blocked: t0, t1, t2 and 4 more, latest reason: why"


def test_a_sentence_stays_under_240_characters() -> None:
    long = "reason " * 200
    tasks = [task(f"task-{'x' * 50}-{n}", TaskState.FAILED, long, n) for n in range(40)]
    for state in (RunState.NEEDS_INPUT, RunState.FAILED, RunState.INCOMPLETE):
        sentence = say(state, tasks)
        assert sentence is not None
        assert len(sentence) < 240
    assert len(say(RunState.FAILED, [], long) or "") < 240


@pytest.mark.parametrize("state", [RunState.COMPLETED_WITH_PR, RunState.MERGED, RunState.CANCELLED])
def test_a_run_that_is_over_has_nothing_to_wait_for(state: RunState) -> None:
    assert say(state, [task("api", TaskState.FAILED, "old trouble")], "it failed once") is None


def test_a_failed_run_with_no_stuck_task_gives_its_last_rationale() -> None:
    tasks = [task("api", TaskState.ACCEPTED)]
    assert say(RunState.FAILED, tasks, "the combined candidate did not pass") == (
        "the combined candidate did not pass"
    )
    assert say(RunState.INCOMPLETE, tasks, None) is None
    assert say(RunState.RUNNING, tasks) is None
    assert say(RunState.PUBLISHING, tasks) is not None


@pytest.fixture
def run_id(store: LocalStore, bundle: Bundle) -> str:
    return submit_run(store, bundle)


def settle(evidence: FileEvidence, run_id: str, task_id: str, attempt: int, cost: str) -> None:
    item = Evidence(
        run_id=run_id,
        task_id=task_id,
        attempt_id=f"{task_id}-{attempt}",
        number=attempt,
        model="sonnet",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="completed",
        ledger_usd=cost,
        ledger_nanos=int(Decimal(cost) * 1_000_000_000),
    )
    evidence.write(run_id, task_id, item.attempt_id, item.model_dump_json().encode())


def carried(store: LocalStore, run_id: str) -> None:
    ready = move(store, make_task(store, run_id), TaskState.READY)
    running = move(store, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    make_attempt(store, running, 1)


class Down:
    """An evidence store that cannot be read right now, as a bucket outage looks."""

    def __init__(self, inner: FileEvidence) -> None:
        self.inner = inner

    def read_all(self, run_id: str) -> Iterator[Found]:
        yield Found(run_id, "bucket/secret", None, UNAVAILABLE)

    def read_one(self, *args: Any, **kwargs: Any) -> Any:
        raise StoreUnavailableError("bucket relay-secret did not answer")


def test_evidence_that_cannot_be_read_stops_the_rebuild_and_names_only_its_type(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    with pytest.raises(StoreUnavailableError):
        summarise(store, Down(evidence), run_id)  # type: ignore[arg-type]
    assert refresh(store, Down(evidence), run_id) == "StoreUnavailableError"  # type: ignore[arg-type]
    assert store.summaries([run_id]) == {}


def test_damaged_evidence_counts_for_nothing_and_the_rest_still_counts(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    evidence.write(run_id, "rust-implementation", "rust-implementation-2", b"{broken")
    summary = summarise(store, evidence, run_id)
    assert summary.settled_usd == Decimal("0.25")
    assert summary.tasks[TaskState.RUNNING] == 1
    assert summary.attempts == 1


def test_a_tally_reads_an_attempts_evidence_once_and_adds_it(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    tally = Tally(store, evidence, store.run(run_id))
    assert tally.rebuild() is None
    assert tally.summary().settled_usd == Decimal("0")
    (attempt,) = store.attempts(run_id, "rust-implementation")
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    reads = []
    real = evidence.read_one

    def counted(*args: Any, **kwargs: Any) -> Any:
        reads.append(args)
        return real(*args, **kwargs)

    evidence.read_one = counted  # type: ignore[method-assign]
    ended = attempt.model_copy(update={"state": AttemptState.SUBMITTED})
    tally.ended(ended)
    tally.ended(ended)
    assert len(reads) == 1
    assert tally.summary().settled_usd == Decimal("0.25")
    assert tally.summary() == summarise(store, evidence, run_id)


def test_a_tally_that_cannot_read_evidence_keeps_the_last_saved_spend(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    store.save_summary(summarise(store, evidence, run_id))
    tally = Tally(store, Down(evidence), store.run(run_id))  # type: ignore[arg-type]
    assert tally.rebuild() == "StoreUnavailableError"
    kept = tally.summary()
    assert kept.settled_usd == Decimal("0.25")
    assert kept.tasks[TaskState.RUNNING] == 1


def test_a_summary_file_that_cannot_be_read_counts_as_missing(
    store: LocalStore, run_id: str
) -> None:
    summary = RunSummary(
        schema_version="1.0",
        run_id=run_id,
        tasks=dict.fromkeys(TaskState, 0),
        attempts=0,
        settled_usd=Decimal("0"),
        updated_at=T0,
    )
    store.save_summary(summary)
    path = store.root / "runs" / run_id / "summary.json"
    assert store.summaries([run_id]) == {run_id: summary}
    path.unlink()
    path.mkdir()
    assert store.summaries([run_id]) == {}
    path.rmdir()
    path.write_text("{not json")
    assert store.summaries([run_id]) == {}
    path.write_text(json.dumps({"run_id": run_id}))
    assert store.summaries([run_id]) == {}
    path.write_bytes(b"\xff\xfe")
    assert store.summaries([run_id]) == {}
