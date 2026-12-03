from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from relay_controller import detecting
from relay_controller.enduring import backoff
from relay_controller.messages import Kind
from relay_domain.events import Actor, ActorKind
from relay_domain.publishing import PublishRequest
from relay_domain.questions import Asker, Question, QuestionKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import TaskRecord

RUN_ID = "0194f5a0-0000-7000-8000-000000000001"
PROJECT = "finite-model"
CUTOVER = datetime(2026, 11, 25, 13, 0, tzinfo=UTC)
BEFORE, AFTER = CUTOVER - timedelta(seconds=1), CUTOVER + timedelta(seconds=1)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def run(state: RunState, updated: datetime = AFTER, version: int = 4) -> RunRecord:
    return RunRecord(
        schema_version="1.0",
        run_id=RUN_ID,
        idempotency_key="key",
        project_id=PROJECT,
        repository="OWNER/REPO",
        source_commit="a" * 40,
        target_branch="main",
        input_revision="b" * 64,
        manifest_sha256="c" * 64,
        budget_total_usd=Decimal("5"),
        state=state,
        version=version,
        submitted_at=BEFORE,
        updated_at=updated,
        deadline_at=AFTER + timedelta(hours=2),
    )


def question(position: int, at: datetime, attempt: str = "api-1") -> Question:
    return Question(
        schema_version="1.0",
        question_id=f"{attempt}-{position}",
        run_id=RUN_ID,
        task_id="api",
        attempt_id=attempt,
        kind=QuestionKind.OTHER,
        text="the secret sk-live-123 is in the config",
        asked_by=Asker.WORKER,
        asked_at=at,
    )


def request(at: datetime) -> PublishRequest:
    return PublishRequest(
        schema_version="1.0", run_id=RUN_ID, requested_by=OWNER, requested_at=at, run_version=4
    )


def task(retries: int, state: TaskState = TaskState.READY, at: datetime = AFTER) -> TaskRecord:
    return TaskRecord(
        schema_version="1.0",
        run_id=RUN_ID,
        task_id="api",
        input_revision="b" * 64,
        state=state,
        version=1,
        infrastructure_retries=retries,
        updated_at=at,
    )


def test_a_question_message_is_per_attempt_counts_pending_and_links_the_first() -> None:
    pending = [question(2, AFTER), question(1, AFTER), question(1, AFTER, "web-1")]
    found = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, pending, CUTOVER)
    assert [(m.key, m.kind, m.link) for m in found] == [
        (f"question/{RUN_ID}/api-1", Kind.QUESTION, f"/questions#question-{RUN_ID}-api-1-1"),
        (f"question/{RUN_ID}/web-1", Kind.QUESTION, f"/questions#question-{RUN_ID}-web-1-1"),
    ]
    assert found[0].body.startswith("2 questions wait")
    assert found[0].urgent


def test_a_question_asked_before_the_cutover_or_in_another_state_is_silent() -> None:
    old = [question(1, BEFORE)]
    assert detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, old, CUTOVER) == []
    fresh = [question(1, AFTER)]
    assert detecting.questions(run(RunState.RUNNING), PROJECT, fresh, CUTOVER) == []


def ready(
    request: PublishRequest | None = None,
    loop_files: bool = False,
    reached: datetime | None = AFTER,
) -> list[str]:
    found = detecting.ready_to_publish(
        run(RunState.PUBLISHING), PROJECT, request, loop_files, reached, CUTOVER
    )
    return [message.key for message in found]


def test_ready_to_publish_is_silent_when_the_loop_publishes_or_a_request_exists() -> None:
    assert ready() == [f"publishing/{RUN_ID}/4"]
    assert ready(loop_files=True) == []
    assert ready(request=request(AFTER)) == []
    assert ready(reached=BEFORE) == []
    assert ready(reached=None) == []


@pytest.mark.parametrize(
    ("state", "kind", "urgent"),
    [
        (RunState.COMPLETED_WITH_PR, Kind.RUN_FINISHED, False),
        (RunState.MERGED, Kind.RUN_FINISHED, False),
        (RunState.FAILED, Kind.RUN_FAILED, True),
        (RunState.INCOMPLETE, Kind.RUN_FAILED, True),
    ],
)
def test_a_run_that_ended_is_told_by_its_state(state: RunState, kind: Kind, urgent: bool) -> None:
    (message,) = detecting.ended(run(state), PROJECT, CUTOVER)
    assert (message.kind, message.urgent, message.link) == (kind, urgent, f"/runs/{RUN_ID}")
    assert message.key.startswith(f"run/{RUN_ID}/")
    assert detecting.ended(run(state, BEFORE), PROJECT, CUTOVER) == []


@pytest.mark.parametrize(("stopped", "urgent"), [(True, False), (False, True)])
def test_a_failed_run_is_not_urgent_when_the_owner_stopped_what_failed(
    stopped: bool, urgent: bool
) -> None:
    (message,) = detecting.ended(run(RunState.INCOMPLETE), PROJECT, CUTOVER, lambda: stopped)
    assert (message.kind, message.urgent) == (Kind.RUN_FAILED, urgent)
    (finished,) = detecting.ended(run(RunState.MERGED), PROJECT, CUTOVER, lambda: True)
    assert finished.kind is Kind.RUN_FINISHED


def test_a_cancelled_or_live_run_is_not_announced_as_ended() -> None:
    for state in (RunState.CANCELLED, RunState.RUNNING, RunState.PAUSED):
        assert detecting.ended(run(state), PROJECT, CUTOVER) == []


def test_a_stuck_request_is_announced_once_by_when_it_was_made() -> None:
    publishing, made = run(RunState.PUBLISHING), request(AFTER)
    (message,) = detecting.publish_stuck(publishing, PROJECT, made, AFTER, CUTOVER)
    assert message.key == f"publish/{RUN_ID}/{int(AFTER.timestamp())}"
    assert detecting.publish_stuck(publishing, PROJECT, made, None, CUTOVER) == []
    assert detecting.publish_stuck(publishing, PROJECT, None, AFTER, CUTOVER) == []
    assert detecting.publish_stuck(publishing, PROJECT, request(BEFORE), BEFORE, CUTOVER) == []


def test_a_task_is_announced_at_the_highest_threshold_its_failures_have_reached() -> None:
    def told(record: TaskRecord) -> list[str]:
        found = detecting.task_infrastructure(run(RunState.RUNNING), PROJECT, [record], 2, CUTOVER)
        return [message.key for message in found]

    three, six = [f"task/{RUN_ID}/api/3"], [f"task/{RUN_ID}/api/6"]
    assert [told(task(n)) for n in range(8)] == [[], [], [], three, three, three, six, six]
    assert told(task(12)) == [f"task/{RUN_ID}/api/12"]
    assert told(task(4, TaskState.RUNNING)) == three
    assert told(task(4, TaskState.FAILED)) == []
    assert told(task(3, at=BEFORE)) == []


def test_failing_steps_are_announced_at_the_loops_thresholds_by_the_failure_time() -> None:
    def told(count: int, failed: datetime) -> list[str]:
        not_before = failed + backoff(count)
        found = detecting.steps_failing(run(RunState.RUNNING), PROJECT, count, not_before, CUTOVER)
        return [message.key for message in found]

    assert [told(n, AFTER) for n in (1, 2, 3, 4)] == [
        [f"step/{RUN_ID}/1"],
        [f"step/{RUN_ID}/2"],
        [],
        [f"step/{RUN_ID}/4"],
    ]
    assert told(1, BEFORE) == []
    assert detecting.steps_failing(run(RunState.RUNNING), PROJECT, None, AFTER, CUTOVER) == []


def test_a_damaged_run_is_announced_by_the_time_of_its_last_event() -> None:
    (message,) = detecting.damaged(RUN_ID, PROJECT, AFTER, CUTOVER)
    assert (message.kind, message.key) == (Kind.LOOP_TROUBLE, f"damaged/{RUN_ID}")
    assert detecting.damaged(RUN_ID, PROJECT, BEFORE, CUTOVER) == []


def test_a_message_whose_id_does_not_fit_is_left_out_and_counted_and_the_rest_stay() -> None:
    odd = run(RunState.FAILED).model_copy(update={"project_id": "has a space and sk-live-123"})
    found = detecting.ended(odd, odd.project_id, CUTOVER)
    assert found == []
    assert found.skipped == 1

    pending = [
        question(1, AFTER, "api-1"),
        question(1, AFTER, "odd-1").model_copy(update={"attempt_id": "odd attempt"}),
        question(1, AFTER, "web-1"),
    ]
    kept = detecting.questions(run(RunState.NEEDS_INPUT), PROJECT, pending, CUTOVER)
    assert [m.key.rsplit("/", 1)[1] for m in kept] == ["api-1", "web-1"]
    assert kept.skipped == 1


def test_a_month_hold_is_told_by_the_month_it_began_in_at_the_time_it_began() -> None:
    late = datetime(2026, 11, 30, 23, 59, tzinfo=UTC)
    (message,) = detecting.month_limit(late, CUTOVER)
    assert (message.kind, message.key, message.link, message.urgent, message.at) == (
        Kind.MONTH_LIMIT,
        "month/2026-11",
        "/budget",
        True,
        late,
    )
    (next_month,) = detecting.month_limit(late + timedelta(minutes=2), CUTOVER)
    assert next_month.key == "month/2026-12"


def test_a_month_hold_is_silent_when_there_is_none_or_it_began_before_the_cutover() -> None:
    assert detecting.month_limit(None, CUTOVER) == []
    assert detecting.month_limit(BEFORE, CUTOVER) == []
