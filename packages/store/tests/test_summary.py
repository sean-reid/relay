"""Building a summary: what it says holds a run up, what it counts, and what it does when evidence fails."""

import json
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, make_attempt, make_task, move, submit_run
from relay_domain.breaker import BreakerRecord
from relay_domain.evidence import Evidence
from relay_domain.quoted import QUOTE_INTRO
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import TaskRecord
from relay_store.errors import StoreUnavailableError
from relay_store.evidence import PROVISIONAL_DETAIL, UNAVAILABLE, FileEvidence, Found
from relay_store.local import LocalStore
from relay_store.summary import blocker, breaking, kept_nanos, refresh, summarise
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


def test_a_reason_that_quotes_a_failure_gives_the_summary_no_quote() -> None:
    reason = (
        "the same failure ended the last 3 attempts; the report has it."
        f"{QUOTE_INTRO}no such image under /Users/sean/work"
    )
    said = say(RunState.INCOMPLETE, [task("api", TaskState.FAILED, reason)])
    assert said == (
        "failed: api, latest reason: the same failure ended the last 3 attempts; the report has it."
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


@pytest.mark.parametrize("state", [RunState.COMPLETED_WITH_PR, RunState.MERGED])
def test_a_run_that_is_over_has_nothing_to_wait_for(state: RunState) -> None:
    assert say(state, [task("api", TaskState.FAILED, "old trouble")], "it failed once") is None


def test_a_cancelled_run_says_how_much_of_its_work_stays() -> None:
    cancelled = task("cli", TaskState.CANCELLED, "the owner cancelled the run")
    one = [task("api", TaskState.ACCEPTED), cancelled]
    two = [task("api", TaskState.ACCEPTED), task("docs", TaskState.ACCEPTED), cancelled]
    assert say(RunState.CANCELLED, one) == "Cancelled; 1 accepted task stays on its branch."
    assert say(RunState.CANCELLED, two) == "Cancelled; 2 accepted tasks stay on its branch."
    assert say(RunState.CANCELLED, [cancelled]) == "Cancelled."
    assert say(RunState.CANCELLED, [task("api", TaskState.FAILED, "old trouble")]) == "Cancelled."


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


def evidence_json(run_id: str, task_id: str, attempt: int, cost: str) -> bytes:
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
    return item.model_dump_json().encode()


def settle(evidence: FileEvidence, run_id: str, task_id: str, attempt: int, cost: str) -> None:
    evidence.write(
        run_id, task_id, f"{task_id}-{attempt}", evidence_json(run_id, task_id, attempt, cost)
    )


def carried(store: LocalStore, run_id: str) -> None:
    ready = move(store, make_task(store, run_id), TaskState.READY)
    running = move(store, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    make_attempt(store, running, 1)


def submitted(store: LocalStore, run_id: str) -> None:
    """Move the carried attempt out of the worker's hands, so its cost counts."""
    (attempt,) = store.attempts(run_id, "rust-implementation")
    move(store, move(store, attempt, AttemptState.RUNNING), AttemptState.SUBMITTED, 3)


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
    submitted(store, run_id)
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    evidence.write(run_id, "rust-implementation", "rust-implementation-2", b"{broken")
    summary = summarise(store, evidence, run_id)
    assert summary.settled_usd == Decimal("0.25")
    assert summary.tasks[TaskState.RUNNING] == 1
    assert summary.attempts == 1


def test_a_tally_reads_an_attempts_final_evidence_and_adds_it(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    tally = Tally(store, evidence, store.run(run_id))
    assert tally.rebuild() is None
    assert tally.summary().settled_usd == Decimal("0")
    (attempt,) = store.attempts(run_id, "rust-implementation")
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    ended = attempt.model_copy(update={"state": AttemptState.SUBMITTED})
    assert not tally.knows(ended)
    tally.ended(ended)
    assert tally.knows(ended)
    assert tally.summary().settled_usd == Decimal("0.25")
    submitted(store, run_id)
    assert tally.summary().settled_usd == summarise(store, evidence, run_id).settled_usd


def test_an_attempt_without_a_final_record_of_its_own_stays_unknown(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    tally = Tally(store, evidence, store.run(run_id))
    tally.rebuild()
    (attempt,) = store.attempts(run_id, "rust-implementation")
    ended = attempt.model_copy(update={"state": AttemptState.SUBMITTED})
    name = (run_id, "rust-implementation", ended.attempt_id)
    tally.ended(ended)
    assert not tally.knows(ended)
    evidence.write(*name, b"{broken")
    tally.ended(ended)
    assert not tally.knows(ended)
    other = json.loads(evidence_json(run_id, "rust-implementation", 1, "0.25"))
    evidence.write(*name, json.dumps({**other, "attempt_id": "rust-implementation-9"}).encode())
    tally.ended(ended)
    assert not tally.knows(ended)
    provisional = {**other, "ledger_usd": "0.00", "detail": PROVISIONAL_DETAIL}
    evidence.write(*name, json.dumps(provisional).encode())
    tally.ended(ended)
    assert not tally.knows(ended)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    tally.ended(ended)
    assert tally.knows(ended)
    assert tally.summary().settled_usd == Decimal("0.25")


def test_the_refusing_scope_is_read_only_from_a_final_record_of_the_attempt(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    tally = Tally(store, evidence, store.run(run_id))
    (attempt,) = store.attempts(run_id, "rust-implementation")
    name = (run_id, "rust-implementation", attempt.attempt_id)
    assert tally.refusal_scope(attempt) is None
    base = json.loads(evidence_json(run_id, "rust-implementation", 1, "0.25"))
    refused = {**base, "refusal_reason": "funds", "refusal_scope": f"task:{run_id}/rust"}
    evidence.write(*name, b"{broken")
    assert tally.refusal_scope(attempt) is None
    other = {**refused, "attempt_id": "rust-implementation-9"}
    evidence.write(*name, json.dumps(other).encode())
    assert tally.refusal_scope(attempt) is None
    provisional = {**refused, "detail": PROVISIONAL_DETAIL}
    evidence.write(*name, json.dumps(provisional).encode())
    assert tally.refusal_scope(attempt) is None
    evidence.write(*name, json.dumps({**refused, "refusal_scope": 7}).encode())
    assert tally.refusal_scope(attempt) is None
    evidence.write(*name, json.dumps(base).encode())
    assert tally.refusal_scope(attempt) is None
    evidence.write(*name, json.dumps(refused).encode())
    assert tally.refusal_scope(attempt) == f"task:{run_id}/rust"


def test_a_tally_that_cannot_read_evidence_keeps_the_last_saved_spend(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    submitted(store, run_id)
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    store.save_summary(summarise(store, evidence, run_id))
    tally = Tally(store, Down(evidence), store.run(run_id))  # type: ignore[arg-type]
    assert tally.rebuild() == "StoreUnavailableError"
    kept = tally.summary()
    assert kept.settled_usd == Decimal("0.25")
    assert kept.tasks[TaskState.RUNNING] == 1


def test_attempts_the_stored_spend_holds_are_not_counted_again_when_they_end(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    (attempt,) = store.attempts(run_id, "rust-implementation")
    submitted = move(store, move(store, attempt, AttemptState.RUNNING), AttemptState.SUBMITTED, 3)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    store.save_summary(summarise(store, evidence, run_id))
    tally = Tally(store, Down(evidence), store.run(run_id))  # type: ignore[arg-type]
    assert tally.rebuild() == "StoreUnavailableError"
    assert tally.knows(submitted)
    settle(FileEvidence(store.scratch), run_id, "rust-implementation", 1, "0.25")
    tally.evidence = evidence
    if not tally.knows(submitted):
        tally.ended(submitted)
    assert tally.summary().settled_usd == Decimal("0.25")


def test_a_rebuild_that_fails_takes_nothing_and_leaves_the_tally_to_be_rebuilt(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    tally = Tally(store, evidence, store.run(run_id))
    assert tally.rebuild() is None
    before = (tally.tasks, tally.settled, tally.stamp, tally.carried)

    class Refusing(LocalStore):
        def attempts(self, *args: Any) -> Any:
            raise StoreUnavailableError("the table did not answer")

    failing = Tally(Refusing(store.root), evidence, store.run(run_id))
    with pytest.raises(StoreUnavailableError):
        failing.rebuild()
    assert not failing.started
    assert (failing.tasks, failing.settled, failing.carried) == ({}, {}, 0)

    class NoSummaries(LocalStore):
        def summaries(self, run_ids: Any) -> Any:
            raise StoreUnavailableError("the table did not answer")

    last = Tally(NoSummaries(store.root), Down(evidence), store.run(run_id))  # type: ignore[arg-type]
    with pytest.raises(StoreUnavailableError):
        last.rebuild()
    assert not last.started
    assert before == (tally.tasks, tally.settled, tally.stamp, tally.carried)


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


def saved_breaker(store: LocalStore, run_id: str, spent: str) -> None:
    store.save_breaker(
        BreakerRecord(
            run_id=run_id,
            candidate="d" * 40,
            ended="finished",
            spent_usd=Decimal(spent),
            saved_at=T0,
        )
    )


def test_the_breakers_saved_cost_is_what_the_summary_counts(store: LocalStore, run_id: str) -> None:
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "breaker", 1, "0.01")
    assert kept_nanos(store, run_id) is None
    assert summarise(store, evidence, run_id).settled_usd == Decimal("0.01")
    saved_breaker(store, run_id, "0.4")
    assert kept_nanos(store, run_id) == 400_000_000
    assert summarise(store, evidence, run_id).settled_usd == Decimal("0.4")


def test_a_damaged_breaker_record_gives_no_cost_and_the_summary_reads_the_evidence(
    store: LocalStore, run_id: str
) -> None:
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "breaker", 1, "0.01")
    (store.root / "runs" / run_id / "breaker.json").write_text("{", "utf-8")
    assert kept_nanos(store, run_id) is None
    assert summarise(store, evidence, run_id).settled_usd == Decimal("0.01")


def test_a_task_named_breaker_is_not_the_breaker_and_its_evidence_is_not_counted_twice() -> None:
    assert breaking([task("breaker", TaskState.READY)]) is False
    assert breaking([task("api", TaskState.READY)]) is True
    assert breaking([]) is True


def test_an_open_attempts_cost_is_counted_only_once_the_run_has_ended(
    store: LocalStore, run_id: str
) -> None:
    carried(store, run_id)
    evidence = FileEvidence(store.scratch)
    settle(evidence, run_id, "rust-implementation", 1, "0.25")
    assert summarise(store, evidence, run_id).settled_usd == 0
    move(store, store.run(run_id), RunState.CANCELLED)
    assert summarise(store, evidence, run_id).settled_usd == Decimal("0.25")
