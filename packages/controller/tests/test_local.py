import json
from pathlib import Path
from typing import Any

import pytest
from slice_support import (
    GOOD,
    SLICE,
    Clock,
    Submit,
    altered,
    scripted,
    show,
    states,
    write,
)

from bundle_fixture import built, seam, submit_stored
from relay_controller.local import carry, run_branch
from relay_controller.main import main
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.worker import Assignment, Feedback
from relay_controller.workspace import Workspace
from relay_domain import acceptance
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.questions import AskedQuestion, QuestionKind
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from relay_store.report import render, status
from repo_fixture import Repo


def test_a_run_is_carried_to_a_checked_candidate(
    repo: Repo, store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    before = repo.snapshot()
    run_id = submit_slice()
    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    assert repo.snapshot() == before

    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api", "cli", "guide"]
    assert [check.outcome for check in candidate.checks] == [CheckOutcome.PASSED] * 3
    workspace = Workspace(store.scratch.workspace(run_id), run.submitted_at)
    assert workspace.ref(run_branch(run_id)) == candidate.head
    assert "reach(start)" in show(store, run_id, f"{candidate.head}:src/api.txt")
    assert "relay-demo" in show(store, run_id, f"{candidate.head}:cli/main.txt")
    assert "# Guide" in show(store, run_id, f"{candidate.head}:docs/guide.md")
    assert not any((store.scratch.workspace(run_id) / "trees").iterdir())

    (guide,) = store.attempts(run_id, "guide")
    assert guide.state is AttemptState.ACCEPTED
    assert "relay-demo" in show(store, run_id, f"{guide.base_commit}:cli/main.txt")
    assert "reach(start)" in show(store, run_id, f"{guide.base_commit}:src/api.txt")
    log = (
        store.scratch.run_directory(run_id) / "tasks/guide/attempts/1/checks/guide-covers-both.log"
    )
    assert guide.checks[0].output == "tasks/guide/attempts/1/checks/guide-covers-both.log"
    assert log.is_file()

    by_entity: dict[tuple[str, str | None, str | None], list[int]] = {}
    for event in store.events(run_id):
        key = (event.entity.value, event.task_id, event.attempt_id)
        by_entity.setdefault(key, []).append(event.new_version)
    assert all(versions == list(range(1, len(versions) + 1)) for versions in by_entity.values())
    assert [e.new_state for e in store.events(run_id) if e.entity.value == "run"] == [
        "queued",
        "running",
        "verifying",
        "publishing",
    ]
    accepted = [
        event
        for event in store.events(run_id)
        if event.entity.value == "attempt" and event.new_state == "accepted"
    ]
    assert [event.evidence for event in accepted] == [
        (f"candidate:{step.head}",) for step in candidate.integrated
    ]
    assert carry(*seam(store), run_id, scripted(), clock) == run


def test_the_same_run_gives_the_same_commits_and_report(
    repo: Repo, tmp_path: Path, submit_slice: Submit, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(), clock)
    first = store.candidate(run_id)
    report = built(store, run_id)
    assert render(built(store, run_id)) == render(report)
    assert json.dumps(built(store, run_id)) == json.dumps(report)

    other = LocalStore(tmp_path / "other")
    index = store.index(store.run(run_id).input_revision)
    upload = other.open_upload(index)
    for entry in index.files:
        with store.input_file(index.content_sha256, entry.path).open("rb") as file:
            other.put(upload, entry.path, file)
    other.finalize(upload)
    origin = store.run(run_id)
    again = submit_stored(
        other, index.content_sha256, "again", store.events(run_id)[0].actor, origin.submitted_at
    )
    carry(*seam(other), again.run.run_id, scripted(), clock)
    second = other.candidate(again.run.run_id)
    assert first is not None
    assert second is not None
    assert second.head == first.head

    text = render(report)
    assert "| api | accepted | code |" in text
    assert "| guide-1 | accepted |" in text
    assert f"- Head `{first.head}` on top of `{first.base_commit}`" in text
    assert "- Combined check guide-covers-both: passed" in text
    assert "  guide  accepted  1 attempts  after api, cli" in status(report)
    assert f"candidate  {first.head}" in status(report)


def test_a_failed_check_is_retried_with_the_reason(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    seen: list[tuple[Feedback, ...]] = []

    class Recording(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "api":
                seen.append(assignment.feedback)
            return super().work(assignment)

    script = altered(api=(write("src/api.txt", "no such word\n"), *GOOD.tasks["api"]))
    run_id = submit_slice()
    run = carry(*seam(store), run_id, lambda w: Recording(script, w.commit_all), clock)
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.detail == "api-has-reach failed (exited with status 1)"
    assert first.checks[0].outcome is CheckOutcome.FAILED
    assert second.state is AttemptState.ACCEPTED
    assert second.fencing_token == first.fencing_token + 1
    assert seen == [
        (),
        (Feedback(attempt=1, check_id="api-has-reach", lines=("exited with status 1",)),),
    ]
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert (task.attempts, task.semantic_attempts) == (2, 1)


def test_work_outside_the_writable_paths_is_never_accepted(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    stray = Step(write={"src/api.txt": "reach\n", "README.md": "# rewritten\n"})
    run_id = submit_slice()
    run = carry(*seam(store), run_id, scripted(altered(api=(stray, stray, stray))), clock)
    assert run.state is RunState.INCOMPLETE
    assert states(store, run_id) == {
        "api": TaskState.FAILED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.CANCELLED,
    }
    attempts = store.attempts(run_id, "api")
    assert len(attempts) == 2
    assert all(attempt.state is AttemptState.REJECTED for attempt in attempts)
    assert attempts[0].detail == "README.md is outside the task's writable paths"
    assert attempts[0].checks == ()
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["cli"]
    assert "# demo" in show(store, run_id, f"{candidate.head}:README.md")


def test_a_crash_is_retried_within_its_own_allowance(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    crash = Step(crash=True)
    once = submit_slice()
    assert carry(
        *seam(store), once, scripted(altered(cli=(crash, *GOOD.tasks["cli"]))), clock
    ).state is (RunState.PUBLISHING)
    first, second = store.attempts(once, "cli")
    assert (first.state, first.failure_category) == (
        AttemptState.CRASHED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert second.state is AttemptState.ACCEPTED


def test_crashes_past_the_allowance_fail_the_task(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    crash = Step(crash=True)
    run_id = submit_slice()
    run = carry(
        *seam(store), run_id, scripted(altered(api=(crash, crash, crash), cli=(crash,) * 3)), clock
    )
    assert run.state is RunState.FAILED
    assert states(store, run_id) == {
        "api": TaskState.FAILED,
        "cli": TaskState.FAILED,
        "guide": TaskState.CANCELLED,
    }
    assert len(store.attempts(run_id, "api")) == 2


def test_a_blocked_worker_leaves_the_run_waiting_for_its_owner(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    blocked = Step(
        status=ResultStatus.BLOCKED,
        summary="which spelling of reach?",
        questions=(
            AskedQuestion(
                kind=QuestionKind.OTHER, text="Which spelling?", choices=("reach", "reaches")
            ),
        ),
    )
    run_id = submit_slice()
    run = carry(*seam(store), run_id, scripted(altered(api=(blocked,))), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id) == {
        "api": TaskState.BLOCKED,
        "cli": TaskState.ACCEPTED,
        "guide": TaskState.PENDING,
    }
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert task.blocker == "the worker needs the owner: which spelling of reach?"
    assert "    the worker needs the owner: which spelling of reach?" in status(
        built(store, run_id)
    )


def test_conflicting_candidates_are_both_kept_and_neither_is_dropped(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    def shared(run: dict[str, Any]) -> None:
        run["tasks"][0]["writable_paths"] = ["src/**"]
        run["tasks"][1]["writable_paths"] = ["src/**", "cli/**"]

    clash = Step(write={"src/api.txt": "the cli says reach differently\n", "cli/main.txt": "x\n"})
    run_id = submit_slice(manifest=shared)
    run = carry(*seam(store), run_id, scripted(altered(cli=(clash,))), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["cli"] is TaskState.BLOCKED
    (attempt,) = store.attempts(run_id, "cli")
    assert attempt.state is AttemptState.REJECTED
    assert attempt.detail.startswith("the candidate conflicts with the run branch at ")
    assert attempt.result is not None
    assert attempt.result.candidate_commit is not None
    assert "differently" in show(store, run_id, f"{attempt.result.candidate_commit}:src/api.txt")
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api"]


def test_a_check_with_no_local_verifier_stored_before_the_rule_never_passes(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lean(checks: dict[str, Any]) -> None:
        checks["checks"][1] = {
            "id": "cli-present",
            "adapter": "document_build",
            "version": 1,
            "environment": "shell@project",
            "timeout_seconds": 30,
        }

    # Every store write path verifies the bundle, so the rule is lifted for the submit step only.
    with monkeypatch.context() as lifted:
        lifted.setattr(acceptance, "EXECUTABLE_ADAPTERS", frozenset(CheckAdapter))
        run_id = submit_slice(acceptance=lean)
    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.NEEDS_INPUT
    (attempt,) = store.attempts(run_id, "cli")
    assert (attempt.state, attempt.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert attempt.checks[0].outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert states(store, run_id)["cli"] is TaskState.BLOCKED


def test_checks_that_pass_alone_can_fail_on_the_combined_candidate(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    def alone(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = ["sh", "-c", "grep -q reach src/api.txt && test ! -e docs"]

    run_id = submit_slice(acceptance=alone)
    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.FAILED
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [check.outcome for check in candidate.checks] == [
        CheckOutcome.FAILED,
        CheckOutcome.PASSED,
        CheckOutcome.PASSED,
    ]
    assert "api-has-reach failed" in store.events(run_id)[-1].rationale


def test_a_source_bundle_without_the_commit_fails_the_run(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    bundle = store.input_file(store.run(run_id).input_revision, "source.bundle")
    bundle.chmod(0o644)
    bundle.write_bytes(b"not a bundle\n")
    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.FAILED
    assert "the source could not be recovered" in store.events(run_id)[-1].rationale
    assert store.tasks(run_id) == ()


def test_the_command_reports_where_the_run_ended(
    store: LocalStore, submit_now: Submit, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_now()
    where = ["--store", str(store.root)]
    assert main(["run", run_id[:8], "--script", str(SLICE / "script.json"), *where]) == 0
    assert capsys.readouterr().out == f"run {run_id}  publishing\n"

    bad = tmp_path / "bad.json"
    bad.write_text('{"tasks": {"api": [{"write": {"../x": "y"}}]}}')
    assert main(["run", run_id, "--script", str(bad), *where]) == 2
    assert capsys.readouterr().err.startswith("bad.json: ")
    assert main(["run", "0000aaaa", "--script", str(SLICE / "script.json"), *where]) == 2
    assert "no run 0000aaaa" in capsys.readouterr().err


def test_worker_text_in_a_rationale_cannot_break_the_history_table(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    blocked = Step(
        status=ResultStatus.BLOCKED,
        summary="spell it a | b\nor c",
        questions=(
            AskedQuestion(
                kind=QuestionKind.OTHER, text="Which spelling?", choices=("reach", "reaches")
            ),
        ),
    )
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(altered(api=(blocked,))), clock)
    text = render(built(store, run_id))
    assert "| the worker needs the owner: spell it a \\| b or c |" in text
    history = text.split("## History\n\n")[1].splitlines()
    rows = [line for line in history[2:] if line]
    assert len(rows) == len(store.events(run_id))
    assert all(line.startswith("| 2026-") and line.endswith(" |") for line in rows)
