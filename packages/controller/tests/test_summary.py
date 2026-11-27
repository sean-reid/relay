"""The summary a scripted run leaves behind, read back from the store and checked against its report."""

from collections.abc import Callable
from decimal import Decimal

import pytest
from slice_support import GOOD, Clock, Submit, altered, scripted, write

from bundle_fixture import built, file_evidence, seam
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.evidence import Evidence
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import RunState, TaskState
from relay_domain.summary import RunSummary
from relay_store.local import LocalStore
from relay_store.summary import summarise

COST = "0.0125"


class Metered(ScriptedWorker):
    """Plays the script and leaves an evidence file for each attempt, as a real worker does."""

    def __init__(self, store: LocalStore, script: Script, workspace: Workspace) -> None:
        super().__init__(script, workspace.commit_all)
        self.store = store

    def work(self, assignment: Assignment) -> TaskResult:
        result = super().work(assignment)
        item = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            model="sonnet",
            effort="medium",
            max_output_tokens=1000,
            max_turns=5,
            outcome="completed",
            ledger_nanos=12_500_000,
            ledger_usd=COST,
        )
        file_evidence(self.store).write(
            assignment.run_id,
            assignment.task.id,
            assignment.attempt_id,
            item.model_dump_json().encode(),
        )
        return result


def metered(store: LocalStore, script: Script = GOOD) -> Callable[[Workspace], Worker]:
    return lambda workspace: Metered(store, script, workspace)


def saved(store: LocalStore, run_id: str) -> RunSummary:
    found = store.summaries([run_id])
    assert run_id in found
    return found[run_id]


def reported_spend(store: LocalStore, run_id: str) -> Decimal:
    report = built(store, run_id)
    costs = [
        Decimal(attempt["evidence"]["ledger_usd"])
        for task in report["tasks"]
        for attempt in task["attempts"]
        if attempt["evidence"]
    ]
    return sum(costs, Decimal(0))


def test_an_accepted_run_is_summarised_with_the_spend_its_report_gives(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    run = carry(*seam(store), run_id, metered(store), clock)
    assert run.state is RunState.PUBLISHING
    summary = saved(store, run_id)
    assert summary.tasks == {**dict.fromkeys(TaskState, 0), TaskState.ACCEPTED: 3}
    assert summary.attempts == 3
    assert summary.settled_usd == reported_spend(store, run_id) == Decimal("0.0375")
    assert summary.blocker is not None
    assert "publish" in summary.blocker
    assert summary == summarise(store, file_evidence(store), run_id)


def test_a_rejected_attempt_and_its_retry_are_both_counted(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    script = altered(api=(write("src/api.txt", "no such word\n"), *GOOD.tasks["api"]))
    run_id = submit_slice()
    carry(*seam(store), run_id, metered(store, script), clock)
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.ACCEPTED] == 3
    assert summary.attempts == 4
    assert summary.settled_usd == reported_spend(store, run_id) == Decimal("0.05")


def test_a_blocked_task_is_named_with_its_reason(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    blocked = Step(status=ResultStatus.BLOCKED, summary="which spelling of reach?")
    run_id = submit_slice()
    run = carry(*seam(store), run_id, metered(store, altered(api=(blocked,))), clock)
    assert run.state is RunState.NEEDS_INPUT
    summary = saved(store, run_id)
    assert summary.tasks == {
        **dict.fromkeys(TaskState, 0),
        TaskState.BLOCKED: 1,
        TaskState.ACCEPTED: 1,
        TaskState.PENDING: 1,
    }
    assert summary.blocker == (
        "api blocked, latest reason: the worker needs the owner: which spelling of reach?"
    )
    assert summary.settled_usd == reported_spend(store, run_id)


def test_failed_tasks_and_a_failed_run_say_what_went_wrong(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    crash = Step(crash=True)
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(altered(api=(crash,) * 3, cli=(crash,) * 3)), clock)
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.FAILED] == 2
    assert summary.tasks[TaskState.CANCELLED] == 1
    assert summary.blocker is not None
    assert summary.blocker.startswith("api, cli failed, latest reason: infrastructure retries")


def test_a_run_that_failed_with_no_failed_task_gives_the_reason_it_failed(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    def alone(checks: dict[str, object]) -> None:
        checks["checks"][0]["argv"] = ["sh", "-c", "grep -q reach src/api.txt && test ! -e docs"]  # type: ignore[index]

    run_id = submit_slice(acceptance=alone)
    assert carry(*seam(store), run_id, scripted(), clock).state is RunState.FAILED
    summary = saved(store, run_id)
    assert summary.blocker is not None
    assert summary.blocker.startswith("the combined candidate did not pass: api-has-reach failed")


def test_a_summary_that_cannot_be_saved_does_not_fail_the_run(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real = store.save_summary
    refused = {"count": 0}

    def flaky(summary: RunSummary) -> None:
        refused["count"] += 1
        if refused["count"] <= 5:
            raise OSError("the disk is full")
        real(summary)

    monkeypatch.setattr(store, "save_summary", flaky)
    run_id = submit_slice()
    assert carry(*seam(store), run_id, scripted(), clock).state is RunState.PUBLISHING
    assert capsys.readouterr().err.count("the summary was not saved: the disk is full") == 5
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.ACCEPTED] == 3
    assert summary == summarise(store, file_evidence(store), run_id)


def test_a_summary_is_saved_at_each_move_a_person_could_look_at(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = store.save_summary
    seen: list[RunSummary] = []

    def spy(summary: RunSummary) -> None:
        seen.append(summary)
        real(summary)

    monkeypatch.setattr(store, "save_summary", spy)
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(), clock)
    accepted = [summary.tasks[TaskState.ACCEPTED] for summary in seen]
    assert accepted == sorted(accepted)
    assert accepted[0] == 0
    assert accepted[-1] == 3
    assert max(summary.attempts for summary in seen) == 3
    assert any(summary.tasks[TaskState.RUNNING] == 1 for summary in seen)
