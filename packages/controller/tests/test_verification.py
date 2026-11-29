import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from slice_support import (
    GOOD,
    Clock,
    Submit,
    altered,
    planting,
    scripted,
    states,
)

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore


def link_to_another_tasks_file(tree: Path) -> None:
    (tree / "cli").mkdir(exist_ok=True)
    (tree / "cli" / "link").symlink_to("../src/api.txt")


def link_to_an_absolute_path(tree: Path) -> None:
    (tree / "cli").mkdir(exist_ok=True)
    (tree / "cli" / "link").symlink_to("/etc/passwd")


def add_a_gitlink(tree: Path) -> None:
    nested = tree / "cli" / "link"
    nested.mkdir(parents=True)
    for args in (["init", "--quiet"], ["commit", "--quiet", "--allow-empty", "-m", "inner"]):
        subprocess.run(["git", "-C", str(nested), *args], check=True, capture_output=True)


@pytest.mark.parametrize(
    ("plant", "kind"),
    [
        (link_to_another_tasks_file, "a symlink"),
        (link_to_an_absolute_path, "a symlink"),
        (add_a_gitlink, "a gitlink"),
    ],
)
def test_a_candidate_with_a_link_in_it_is_refused(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    plant: Callable[[Path], None],
    kind: str,
) -> None:
    run_id = submit_slice()
    run = carry(*seam(store), run_id, planting(cli=plant), clock)
    assert run.state is RunState.INCOMPLETE
    assert states(store, run_id)["cli"] is TaskState.FAILED
    first, *_ = store.attempts(run_id, "cli")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.detail == f"cli/link is {kind}, not a regular file"
    assert first.checks == ()
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api"]


def test_checks_cannot_walk_up_to_the_repository_or_the_records(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    probe = (
        "grep -q reach src/api.txt && test ! -e .git && ! git rev-parse --git-dir "
        "&& ! git update-ref refs/heads/stolen HEAD && "
        "d=$PWD; while :; do for n in repo.git run.json events.jsonl; do "
        'test ! -e "$d/$n" || exit 1; done; test "$d" = / && break; d=$(dirname "$d"); done'
    )

    def alone(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = ["sh", "-c", f"{probe} >/dev/null 2>&1"]

    run_id = submit_slice(acceptance=alone)
    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    repo = store.scratch.workspace(run_id) / "repo.git"
    heads = subprocess.run(
        ["git", "-C", str(repo), "for-each-ref", "refs/heads"], capture_output=True, text=True
    ).stdout
    assert "stolen" not in heads


def timing_out(marker: Path, wait: int = 30) -> Callable[[dict[str, Any]], None]:
    script = f"grep -q reach src/api.txt && {{ test -e {marker} && exit 0; touch {marker}; sleep {wait}; }}"

    def alter(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = ["sh", "-c", script]
        checks["checks"][0]["timeout_seconds"] = 1

    return alter


@pytest.mark.parametrize("enduring", [False, True])
def test_a_check_that_times_out_is_a_semantic_rejection_and_the_retry_hears_of_it(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path, enduring: bool
) -> None:
    seen: list[Assignment] = []

    class Watching(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            seen.append(assignment)
            return super().work(assignment)

    script = altered(api=(*GOOD.tasks["api"], *GOOD.tasks["api"]))
    run_id = submit_slice(acceptance=timing_out(tmp_path / "marker"))
    run = carry(
        *seam(store),
        run_id,
        lambda workspace: Watching(script, workspace.commit_all),
        clock,
        enduring=enduring,
    )
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks[0].outcome is CheckOutcome.FAILED
    assert first.checks[0].detail == "api-has-reach timed out after 1 second"
    assert second.state is AttemptState.ACCEPTED
    (retry,) = [a for a in seen if a.task.id == "api" and a.number == 2]
    assert [line for entry in retry.feedback for line in entry.lines] == [
        "api-has-reach timed out after 1 second"
    ]
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (1, 0)


@pytest.mark.parametrize("enduring", [False, True])
def test_a_check_that_keeps_timing_out_fails_the_task_when_the_allowance_is_spent(
    store: LocalStore, submit_slice: Submit, clock: Clock, enduring: bool
) -> None:
    def always(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = ["sleep", "30"]
        checks["checks"][0]["timeout_seconds"] = 1

    script = altered(api=(*GOOD.tasks["api"], *GOOD.tasks["api"]))
    run_id = submit_slice(acceptance=always)
    run = carry(*seam(store), run_id, scripted(script), clock, enduring=enduring)
    assert run.state is RunState.INCOMPLETE
    assert states(store, run_id)["api"] is TaskState.FAILED
    attempts = store.attempts(run_id, "api")
    assert [attempt.failure_category for attempt in attempts] == [FailureCategory.SEMANTIC] * 2
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (2, 0)
    assert task.blocker.startswith("attempt 2 of 2 allowed was turned down")


class Crafted(ScriptedWorker):
    """Commits a tree that names a blob the repository does not have."""

    def __init__(self, workspace: Workspace) -> None:
        super().__init__(GOOD, workspace.commit_all)
        self._repo = workspace.repo

    def work(self, assignment: Assignment) -> TaskResult:
        if assignment.task.id != "cli":
            return super().work(assignment)
        env = os.environ | {
            "GIT_DIR": str(self._repo),
            "GIT_INDEX_FILE": str(assignment.tree.parent / f"{assignment.attempt_id}.index"),
        }

        def plumbing(*args: str) -> str:
            done = subprocess.run(
                ["git", *args], env=env, capture_output=True, text=True, check=True
            )
            return done.stdout.strip()

        plumbing("read-tree", assignment.base_commit)
        plumbing("update-index", "--add", "--cacheinfo", f"100644,{'e' * 40},cli/main.txt")
        tree = plumbing("write-tree", "--missing-ok")
        commit = plumbing("commit-tree", tree, "-p", assignment.base_commit, "-m", "hand made")
        return TaskResult(
            status=ResultStatus.CANDIDATE,
            summary="hand made",
            candidate_commit=commit,
            artifacts=(),
            checks_claimed=(),
            uncertainties=(),
            proposed_decisions=(),
            next_context="",
        )


def test_a_candidate_git_cannot_export_is_turned_down_as_a_semantic_failure(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    run = carry(*seam(store), run_id, lambda workspace: Crafted(workspace), clock)
    assert run.state is RunState.INCOMPLETE
    assert states(store, run_id)["cli"] is TaskState.FAILED
    attempts = store.attempts(run_id, "cli")
    assert [attempt.state for attempt in attempts] == [AttemptState.REJECTED] * 2
    assert all(attempt.failure_category is FailureCategory.SEMANTIC for attempt in attempts)
    assert attempts[0].detail.startswith("git could not process the candidate: ")
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "cli"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (2, 0)


def test_a_check_whose_program_is_missing_from_the_candidate_tree_is_a_semantic_rejection(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    def missing(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = ["./src/tool"]

    run_id = submit_slice(acceptance=missing)
    carry(*seam(store), run_id, scripted(), clock)
    (first, *_) = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks[0].detail == (
        "api-has-reach could not be started: its program is missing or not executable"
    )
    (task,) = [task for task in store.tasks(run_id) if task.task_id == "api"]
    assert task.infrastructure_retries == 0


@pytest.mark.parametrize(
    "alter",
    [
        {"argv": ["./src/tool"], "protected_paths": ["src/tool"]},
        {"argv": ["./tools/check.sh"]},
    ],
    ids=["protected", "outside the writable paths"],
)
def test_a_missing_program_the_candidate_cannot_have_removed_blocks_the_task(
    store: LocalStore, submit_slice: Submit, clock: Clock, alter: dict[str, Any]
) -> None:
    def change(checks: dict[str, Any]) -> None:
        checks["checks"][0].update(alter)

    run_id = submit_slice(acceptance=change)
    run = carry(*seam(store), run_id, scripted(), clock)
    assert run.state is RunState.NEEDS_INPUT
    (first,) = store.attempts(run_id, "api")
    assert first.failure_category is FailureCategory.INFRASTRUCTURE
    assert first.checks[0].outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert states(store, run_id)["api"] is TaskState.BLOCKED


def test_a_program_the_candidate_removed_from_its_writable_paths_rejects_the_attempt(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    def program(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = ["./src/api.txt"]

    run_id = submit_slice(acceptance=program)
    make = planting(api=lambda tree: (tree / "src" / "api.txt").unlink())
    carry(*seam(store), run_id, make, clock)
    (first, *_) = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks[0].detail == (
        "api-has-reach could not be started: its program is missing or not executable"
    )
