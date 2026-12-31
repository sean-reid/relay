from typing import Any

from slice_support import Clock, Submit, altered, scripted, states, write

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.worker import Assignment, Feedback
from relay_domain.results import TaskResult
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore

UNCHANGED = "nothing yet\n"


def api_only(run: dict[str, Any]) -> None:
    run["tasks"] = run["tasks"][:1]


def cli_undoes_api(run: dict[str, Any]) -> None:
    api, cli = run["tasks"][:2]
    cli["writable_paths"] = ["src/**"]
    cli["depends_on"] = ["api"]
    run["tasks"] = [api, cli]


def checks_that_pass_anywhere(checks: dict[str, Any]) -> None:
    for check in checks["checks"]:
        check["argv"] = ["true"]


def test_an_attempt_that_changed_no_file_is_refused_with_feedback(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    seen: list[tuple[Feedback, ...]] = []

    class Recording(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            seen.append(assignment.feedback)
            return super().work(assignment)

    script = altered(api=(Step(), write("src/api.txt", "reach\n")))
    run_id = submit_slice(manifest=api_only, acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, lambda w: Recording(script, w.commit_all), clock)
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.detail == "the attempt changed no file"
    assert first.checks == ()
    assert second.state is AttemptState.ACCEPTED
    assert seen == [
        (),
        (Feedback(attempt=1, check_id="attempt", lines=("the attempt changed no file",)),),
    ]


def test_a_task_that_never_changes_a_file_fails_and_the_run_does_not_publish(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(manifest=api_only, acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, scripted(altered(api=(Step(), Step()))), clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id) == {"api": TaskState.FAILED}
    assert {a.detail for a in store.attempts(run_id, "api")} == {"the attempt changed no file"}


def test_a_dependent_task_that_changes_a_file_on_top_of_another_tasks_work_is_accepted(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    script = altered(
        api=(write("src/api.txt", "reach\n"),),
        cli=(write("src/other.txt", "more\n"),),
    )
    run_id = submit_slice(manifest=cli_undoes_api, acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "cli")
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.base_commit != run.source_commit


def test_tasks_that_cancel_out_fail_the_run_before_any_check_runs(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    script = altered(
        api=(write("src/api.txt", "reach\n"),),
        cli=(write("src/api.txt", UNCHANGED),),
    )
    run_id = submit_slice(manifest=cli_undoes_api, acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.FAILED
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert candidate.head != run.source_commit
    assert candidate.checks == ()
    assert store.events(run_id)[-1].rationale == (
        f"the combined change has nothing that differs from the source commit {run.source_commit}"
    )
