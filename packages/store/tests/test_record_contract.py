from datetime import timedelta
from typing import Any

import pytest

from bundle_fixture import COMMIT, Bundle
from records_fixture import (
    CONTROLLER,
    OWNER,
    T0,
    make_attempt,
    make_task,
    move,
    submit_run,
)
from relay_domain.events import IllegalTransitionError, StaleVersionError
from relay_domain.publishing import late_problem, unchecked_problem
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import CandidateRecord, Integration
from relay_store.dynamo import DynamoRecords
from relay_store.errors import NotPublishingError, StoreError, UnknownRunError
from relay_store.records import Records


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_every_move_is_stored_with_its_event(records: Records, run_id: str) -> None:
    run = records.advance(
        records.run(run_id), RunState.RUNNING, actor=CONTROLLER, at=T0, rationale="capacity is free"
    )
    assert (run.state, run.version) == (RunState.RUNNING, 2)
    assert records.run(run_id) == run

    task = make_task(records, run_id)
    ready = move(records, task, TaskState.READY)
    running = move(records, ready.model_copy(update={"attempts": 1}), TaskState.RUNNING, 2)
    assert records.tasks(run_id) == (running,)
    assert (running.state, running.version, running.attempts) == (TaskState.RUNNING, 2, 1)

    events = records.events(run_id)
    assert [(event.entity.value, event.new_state, event.new_version) for event in events] == [
        ("run", "queued", 1),
        ("run", "running", 2),
        ("task", "ready", 1),
        ("task", "running", 2),
    ]
    assert events[-1].task_id == task.task_id


def test_a_stale_or_illegal_move_changes_nothing(records: Records, run_id: str) -> None:
    task = make_task(records, run_id)
    ready = move(records, task, TaskState.READY)
    with pytest.raises(StaleVersionError):
        move(records, task, TaskState.CANCELLED)
    with pytest.raises(IllegalTransitionError):
        move(records, ready, TaskState.ACCEPTED)
    assert records.tasks(run_id) == (ready,)
    assert len(records.events(run_id)) == 2


def test_attempts_are_listed_in_the_order_they_were_made(records: Records, run_id: str) -> None:
    task = make_task(records, run_id)
    for number in (2, 10, 1, 9):
        make_attempt(records, task, number)
    first = records.attempts(run_id, task.task_id)[0]
    moved = move(records, first, AttemptState.RUNNING)
    numbers = [attempt.number for attempt in records.attempts(run_id, task.task_id)]
    assert numbers == [1, 2, 9, 10]
    assert records.attempts(run_id, task.task_id)[0] == moved
    assert records.events(run_id)[-1].attempt_id == f"{task.task_id}-1"
    assert records.attempts(run_id, "documentation") == ()


def test_the_attempts_of_several_tasks_are_read_as_each_task_alone_would_give_them(
    records: Records, run_id: str
) -> None:
    for name, numbers in (
        ("rust-implementation", (2, 10, 1)),
        ("lean-proof", (1,)),
        ("docs", (3,)),
    ):
        task = make_task(records, run_id, name)
        for number in numbers:
            make_attempt(records, task, number)
    make_task(records, run_id, "idle")
    asked = ["lean-proof", "idle", "rust-implementation", "missing"]
    found = records.attempts_by_task(run_id, asked)
    assert list(found) == asked
    for name in asked:
        assert found[name] == records.attempts(run_id, name)
    assert [attempt.number for attempt in found["rust-implementation"]] == [1, 2, 10]
    assert found["idle"] == found["missing"] == ()


def test_the_attempts_of_a_run_that_does_not_exist_are_refused(records: Records) -> None:
    with pytest.raises(UnknownRunError):
        records.attempts_by_task("0194f5a0-0000-7000-8000-000000000001", ["rust-implementation"])


def test_no_tasks_asked_for_reads_nothing_on_either_store(records: Records, run_id: str) -> None:
    unknown = "0194f5a0-0000-7000-8000-000000000001"
    assert records.attempts_by_task(run_id, []) == {}
    assert records.attempts_by_task(unknown, []) == {}


def test_a_record_is_created_once(records: Records, run_id: str) -> None:
    task = make_task(records, run_id)
    with pytest.raises(StoreError, match="already has a record"):
        records.create(task)
    make_attempt(records, task, 1)
    with pytest.raises(StoreError, match="already has a record"):
        make_attempt(records, task, 1)


def test_the_candidate_is_replaced_whole(records: Records, run_id: str) -> None:
    assert records.candidate(run_id) is None
    first = CandidateRecord(schema_version="1.0", run_id=run_id, base_commit=COMMIT, head=COMMIT)
    records.save_candidate(first)
    assert records.candidate(run_id) == first
    step = Integration(
        task_id="lean-proof", attempt_id="lean-proof-1", candidate_commit="2" * 40, head="3" * 40
    )
    second = first.model_copy(update={"head": "3" * 40, "integrated": (step,)})
    records.save_candidate(second)
    assert records.candidate(run_id) == second


def publishing(records: Records, run_id: str) -> RunRecord:
    run = records.run(run_id)
    for target in (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING):
        run = move(records, run, target)
    return run


def test_a_publishing_run_takes_a_request_that_is_read_back(records: Records, run_id: str) -> None:
    run = publishing(records, run_id)
    assert records.publish_request(run_id) is None
    made = records.request_publish(run, OWNER, T0)
    assert made.created
    request = made.request
    assert (request.run_id, request.requested_by, request.requested_at) == (run_id, OWNER, T0)
    assert (request.run_version, request.problem, request.attempted_at) == (run.version, None, None)
    assert records.publish_request(run_id) == request
    assert records.run(run_id) == run
    assert len(records.events(run_id)) == 4


def test_a_request_made_again_while_pending_comes_back_unchanged(
    records: Records, run_id: str
) -> None:
    run = publishing(records, run_id)
    first = records.request_publish(run, OWNER, T0)
    again = records.request_publish(run, OWNER, T0 + timedelta(minutes=5))
    assert (again.created, again.request) == (False, first.request)
    assert records.publish_request(run_id) == first.request


def test_a_request_for_a_run_that_moved_is_stale(records: Records, run_id: str) -> None:
    run = publishing(records, run_id)
    records.advance(run, RunState.COMPLETED_WITH_PR, actor=CONTROLLER, at=T0, rationale="done")
    with pytest.raises(StaleVersionError) as raised:
        records.request_publish(run, OWNER, T0)
    assert (raised.value.expected, raised.value.actual) == (run.version, run.version + 1)
    assert records.publish_request(run_id) is None


def test_a_request_for_a_run_that_is_not_publishing_is_refused(
    records: Records, run_id: str
) -> None:
    queued = records.run(run_id)
    with pytest.raises(NotPublishingError, match="queued"):
        records.request_publish(queued, OWNER, T0)
    assert records.publish_request(run_id) is None


def test_a_request_for_an_unknown_run_is_refused(records: Records, run_id: str) -> None:
    run = records.run(run_id)
    ghost = run.model_copy(update={"run_id": "11111111-2222-4333-8444-555555555555"})
    with pytest.raises(UnknownRunError):
        records.request_publish(ghost, OWNER, T0)
    with pytest.raises(UnknownRunError):
        records.publish_request(ghost.run_id)


def test_a_failed_attempt_is_recorded_on_the_request(records: Records, run_id: str) -> None:
    run = publishing(records, run_id)
    request = records.request_publish(run, OWNER, T0).request
    later = T0 + timedelta(minutes=2)
    failed = records.fail_publish(request, "The branch is taken.", later)
    assert (failed.problem, failed.attempted_at) == ("The branch is taken.", later)
    assert (failed.requested_at, failed.run_version) == (request.requested_at, request.run_version)
    assert records.publish_request(run_id) == failed


def test_a_retry_replaces_a_failed_request_with_a_fresh_one(records: Records, run_id: str) -> None:
    run = publishing(records, run_id)
    request = records.request_publish(run, OWNER, T0).request
    records.fail_publish(request, "The branch is taken.", T0 + timedelta(minutes=2))
    retried = records.request_publish(run, OWNER, T0 + timedelta(minutes=9))
    assert retried.created
    fresh = retried.request
    assert (fresh.requested_at, fresh.problem, fresh.attempted_at) == (
        T0 + timedelta(minutes=9),
        None,
        None,
    )
    assert records.publish_request(run_id) == fresh


def test_a_failure_does_not_overwrite_a_request_made_since(records: Records, run_id: str) -> None:
    run = publishing(records, run_id)
    old = records.request_publish(run, OWNER, T0).request
    records.fail_publish(old, "The branch is taken.", T0 + timedelta(minutes=1))
    fresh = records.request_publish(run, OWNER, T0 + timedelta(minutes=2)).request
    assert records.fail_publish(old, "Stale news.", T0 + timedelta(minutes=3)) == fresh
    assert records.publish_request(run_id) == fresh


def test_a_failure_is_refused_for_an_unknown_run_and_for_a_run_with_no_request(
    records: Records, run_id: str
) -> None:
    run = publishing(records, run_id)
    request = records.request_publish(run, OWNER, T0).request
    unknown = request.model_copy(update={"run_id": "11111111-2222-4333-8444-555555555555"})
    with pytest.raises(UnknownRunError):
        records.fail_publish(unknown, "No.", T0)
    other = submit_run(records, Bundle(), "key-2")
    with pytest.raises(StoreError, match="no publish request"):
        records.fail_publish(request.model_copy(update={"run_id": other}), "No.", T0)


def test_the_run_moving_during_the_write_defeats_the_request(
    dynamo: DynamoRecords, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = publishing(dynamo, submit_run(dynamo, bundle))
    read = dynamo._run
    moved: list[bool] = []

    def stale_once(rid: str, deadline: float) -> RunRecord:
        found = read(rid, deadline)
        if not moved:
            moved.append(True)
            dynamo.advance(run, RunState.COMPLETED_WITH_PR, actor=CONTROLLER, at=T0, rationale="x")
        return found

    monkeypatch.setattr(dynamo, "_run", stale_once)
    with pytest.raises(StaleVersionError):
        dynamo.request_publish(run, OWNER, T0)
    assert dynamo.publish_request(run.run_id) is None


def test_the_request_changing_during_the_write_is_read_again(
    dynamo: DynamoRecords, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = publishing(dynamo, submit_run(dynamo, bundle))
    read: Any = dynamo._get
    raced: list[bool] = []

    def rival_first(pk: str, sk: str, deadline: float) -> Any:
        item = read(pk, sk, deadline)
        if sk == "PUBLISH" and not raced:
            raced.append(True)
            dynamo.request_publish(run, OWNER, T0 + timedelta(minutes=1))
        return item

    monkeypatch.setattr(dynamo, "_get", rival_first)
    made = dynamo.request_publish(run, OWNER, T0 + timedelta(minutes=2))
    assert not made.created
    assert made.request.requested_at == T0 + timedelta(minutes=1)


def reverified(records: Records, run: RunRecord) -> RunRecord:
    for target in (RunState.VERIFYING, RunState.PUBLISHING):
        run = move(records, run, target, 20)
    return run


def test_a_request_made_at_an_older_version_is_replaced_pending_or_failed(
    records: Records, run_id: str
) -> None:
    run = publishing(records, run_id)
    pending = records.request_publish(run, OWNER, T0).request
    again = reverified(records, run)
    fresh = records.request_publish(again, OWNER, T0 + timedelta(hours=1))
    assert fresh.created
    assert (fresh.request.run_version, fresh.request.problem) == (again.version, None)
    assert fresh.request != pending
    assert records.publish_request(run_id) == fresh.request

    records.fail_publish(fresh.request, "The branch is taken.", T0 + timedelta(hours=2))
    last = reverified(records, again)
    replaced = records.request_publish(last, OWNER, T0 + timedelta(hours=3))
    assert (replaced.created, replaced.request.run_version) == (True, last.version)
    assert replaced.request.problem is None


def test_a_failure_racing_a_fresh_retry_does_not_overwrite_it(
    dynamo: DynamoRecords, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = publishing(dynamo, submit_run(dynamo, bundle))
    old = dynamo.request_publish(run, OWNER, T0).request
    dynamo.fail_publish(old, "The branch is taken.", T0 + timedelta(minutes=1))
    pending = dynamo.request_publish(run, OWNER, T0 + timedelta(minutes=2)).request
    read: Any = dynamo._get
    raced: list[bool] = []

    def retried_after_the_read(pk: str, sk: str, deadline: float) -> Any:
        item = read(pk, sk, deadline)
        if sk == "PUBLISH" and not raced:
            raced.append(True)
            dynamo.fail_publish(pending, "First failure.", T0 + timedelta(minutes=3))
            dynamo.request_publish(run, OWNER, T0 + timedelta(minutes=4))
        return item

    monkeypatch.setattr(dynamo, "_get", retried_after_the_read)
    result = dynamo.fail_publish(pending, "Late failure.", T0 + timedelta(minutes=5))
    monkeypatch.undo()
    assert result.problem is None
    assert result.requested_at == T0 + timedelta(minutes=4)
    assert dynamo.publish_request(run.run_id) == result


def _summary(run_id: str, **changes: Any) -> RunSummary:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": run_id,
        "tasks": {state.value: 0 for state in TaskState},
        "attempts": 0,
        "settled_usd": "0.00",
        "blocker": None,
        "updated_at": T0,
    }
    return RunSummary.model_validate(data | changes)


def test_a_summary_is_saved_and_replaced_whole(records: Records, run_id: str) -> None:
    first = _summary(run_id, attempts=1, settled_usd="0.0792")
    records.save_summary(first)
    assert records.summaries([run_id]) == {run_id: first}
    second = _summary(run_id, attempts=2, settled_usd="0.1", blocker="parse is blocked")
    records.save_summary(second)
    assert records.summaries([run_id]) == {run_id: second}


def test_a_run_without_a_summary_is_left_out(records: Records, run_id: str, bundle: Bundle) -> None:
    other = submit_run(records, bundle, key="key-2")
    records.save_summary(_summary(other))
    assert records.summaries([run_id]) == {}
    assert set(records.summaries([run_id, other, "run-unknown"])) == {other}
    assert records.summaries([]) == {}


def test_a_summary_needs_its_run(records: Records) -> None:
    with pytest.raises(UnknownRunError):
        records.save_summary(_summary("run-unknown"))


def test_a_page_of_more_than_a_hundred_runs_is_read_whole(records: Records, bundle: Bundle) -> None:
    ids = [submit_run(records, bundle, key=f"page-{number}") for number in range(230)]
    for number, run_id in enumerate(ids):
        if number % 3:
            records.save_summary(_summary(run_id, attempts=number))
    found = records.summaries([*ids, ids[0]])
    assert {run_id: found[run_id].attempts for run_id in found} == {
        run_id: number for number, run_id in enumerate(ids) if number % 3
    }


def test_a_late_problem_replaces_a_failed_one_and_another_problem_does_not(
    records: Records, run_id: str
) -> None:
    run = publishing(records, run_id)
    first = records.fail_publish(
        records.request_publish(run, OWNER, T0).request, "The branch is taken.", T0
    )
    again = records.fail_publish(first, "Something else.", T0 + timedelta(minutes=1))
    assert again == first
    for index, problem in enumerate(
        (
            late_problem("https://github.com/o/r/pull/1", "the run was cancelled"),
            late_problem("https://github.com/o/r/pull/1", "the run was cancelled", merged=True),
            unchecked_problem("relay/run-1"),
        )
    ):
        held = records.publish_request(run_id)
        assert held is not None
        later = T0 + timedelta(minutes=2 + index)
        written = records.fail_publish(held, problem, later)
        assert (written.problem, written.attempted_at) == (problem, later)
        assert records.publish_request(run_id) == written
