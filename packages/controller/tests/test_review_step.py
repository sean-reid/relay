"""The review of a change task's diff through the real controller and store, with the scripted
worker standing in for the model."""

import json
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from held_out_support import HIDDEN, SCRIPT, SECRET, prepare_held_out
from held_out_support import submit_held_out as submit_held_out
from slice_support import GOOD, OWNER, Clock, Metered, states, submit_slice_to, write

from bundle_fixture import file_evidence, seam
from relay_cli.submit import submit
from relay_controller import reviewing
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.questions import ACCEPT_AS_IS, STOP
from relay_domain.review import REVIEW_REJECTED, ReviewVerdict
from relay_domain.routes import TOP_CODE
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from relay_store.report import build, status
from repo_fixture import Repo

DIFF = (
    "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n"
    "+reach(start) lists every state reachable from start\n"
)
APPROVE = ReviewVerdict(verdict="approve")
FINDING = {"file": "src/api.txt", "line": 1, "problem": "The note does not say what reach returns."}
REJECT = ReviewVerdict.model_validate({"verdict": "reject", "findings": [FINDING]})
SECOND = "reach(start) lists every state reachable from start\n"


def as_change(run: dict[str, Any]) -> None:
    run["schema_version"] = "1.5"
    run["tasks"][0]["change"] = True
    run["execution"]["max_semantic_attempts_per_task"] = 3
    run["tasks"][0]["acceptance_checks"] = ["api-has-reach", "api-snapshot"]


def with_snapshot(checks: dict[str, Any]) -> None:
    checks["schema_version"] = "1.2"
    checks["checks"].append(
        {
            "id": "api-snapshot",
            "adapter": "snapshot",
            "version": 1,
            "environment": "shell@project",
            "argv": ["cat", "src/api.txt"],
            "timeout_seconds": 30,
            "expected_diff": "table.diff",
            "protected_paths": ["table.diff"],
        }
    )


def submit_change(repo: Repo, store: LocalStore) -> str:
    repo.write("table.diff", DIFF)
    repo.commit("add the expected diff")
    return submit_slice_to(repo, store, store, as_change, with_snapshot)


class Judging(Metered):
    """The metered worker, which keeps what each review was given and what each attempt was told."""

    def __init__(self, workspace: Workspace, script: Script, evidence: Any) -> None:
        super().__init__(evidence, script, workspace)
        self.reviews: list[Assignment] = []
        self.review_trees: list[dict[str, bytes]] = []
        self.worked: list[Assignment] = []

    def work(self, assignment: Assignment) -> Any:
        self.worked.append(assignment)
        return super().work(assignment)

    def review(self, assignment: Assignment) -> ReviewVerdict:
        self.reviews.append(assignment)
        self.review_trees.append(
            {
                path.relative_to(assignment.tree).as_posix(): path.read_bytes()
                for path in assignment.tree.rglob("*")
                if path.is_file()
            }
        )
        found = super().review(assignment)
        self._leave(assignment)
        return found


def judging(
    kept: list[Judging], script: Script, store: LocalStore
) -> Callable[[Workspace], Worker]:
    def make(workspace: Workspace) -> Worker:
        made = Judging(workspace, script, file_evidence(store))
        kept.append(made)
        return made

    return make


def scripted(*verdicts: ReviewVerdict, seconds: tuple[str, ...] = ()) -> Script:
    """The api task works once and, after each rejection, writes the next text; attempt numbers
    skip the review's, so a filler step stands where a review ran."""
    filler = Step(summary="a review ran here")
    steps: list[Step] = [GOOD.tasks["api"][0]]
    for text in seconds:
        steps += [filler, write("src/api.txt", text, summary="answer the review")]
    return GOOD.model_copy(
        update={"tasks": {**GOOD.tasks, "api": tuple(steps)}, "reviews": {"api": verdicts}}
    )


def run_once(
    repo: Repo, store: LocalStore, clock: Clock, script: Script
) -> tuple[str, list[Judging], Any]:
    run_id = submit_change(repo, store)
    kept: list[Judging] = []
    done = carry(*seam(store), run_id, judging(kept, script, store), clock)
    return run_id, kept, done


def attempts(store: LocalStore, run_id: str, task: str = "api") -> list[Any]:
    return list(store.attempts(run_id, task))


def test_an_approved_change_is_accepted_and_the_review_is_an_attempt_of_its_own(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, kept, done = run_once(repo, store, clock, scripted(APPROVE))
    assert done.state is RunState.PUBLISHING
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    work, review = attempts(store, run_id)
    assert (work.state, work.review) == (AttemptState.ACCEPTED, None)
    assert review.state is AttemptState.ACCEPTED
    assert review.review.subject == work.attempt_id
    assert review.review.verdict == APPROVE
    assert review.route_policy == TOP_CODE
    assert (review.review.reviewer_model, review.review.worker_model) == (
        "claude-opus-5-5",
        "claude-sonnet-5-5",
    )
    assert [check.check_id for check in review.checks] == ["api-has-reach", "api-snapshot"]
    assert len(kept[0].reviews) == 1


def test_a_task_that_is_not_a_change_is_never_reviewed(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, store, store)
    kept: list[Judging] = []
    carry(*seam(store), run_id, judging(kept, GOOD, store), clock)
    assert kept[0].reviews == []
    assert all(each.review is None for each in attempts(store, run_id))


def test_the_review_is_given_the_goal_the_diff_the_check_results_and_a_tree_of_the_candidate(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, kept, _ = run_once(repo, store, clock, scripted(APPROVE))
    (given,) = kept[0].reviews
    assert given.task.goal == "Add the reach function to the API notes."
    assert given.route_policy == TOP_CODE
    assert "Files changed: src/api.txt" in given.showing
    assert "+reach(start) lists every state reachable from start" in given.showing
    assert "- api-has-reach: passed\n- api-snapshot: passed" in given.showing
    assert kept[0].review_trees[0]["src/api.txt"].startswith(b"reach(start)")
    assert given.base_commit == attempts(store, run_id)[0].base_commit


def test_a_rejection_turns_the_candidate_down_and_its_findings_reach_the_next_attempt(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = scripted(REJECT, APPROVE, seconds=(SECOND,))
    run_id, kept, _done = run_once(repo, store, clock, script)
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    first, review, second, approval = attempts(store, run_id)
    assert (first.state, first.failure_category) == (AttemptState.REJECTED, FailureCategory.REVIEW)
    assert first.detail.splitlines() == [
        REVIEW_REJECTED,
        "src/api.txt:1: The note does not say what reach returns.",
    ]
    assert review.review.verdict == REJECT
    assert second.state is AttemptState.ACCEPTED
    told = list(kept[0].worked[1].feedback)
    assert [(entry.attempt, entry.check_id) for entry in told] == [(1, "review")]
    assert told[0].lines == tuple(first.detail.splitlines())
    assert approval.review.verdict == APPROVE


def test_the_third_rejection_asks_the_owner_and_accepting_it_as_it_is_accepts_it_unchanged(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = scripted(REJECT, REJECT, REJECT, seconds=(SECOND, SECOND))
    run_id = submit_change(repo, store)
    first: list[Judging] = []
    done = carry(*seam(store), run_id, judging(first, script, store), clock)
    assert done.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    (question,) = (each for each in store.questions(run_id) if each.pending)
    assert question.choices == (ACCEPT_AS_IS, STOP)
    assert "rejected task api 3 times" in question.text
    assert "src/api.txt:1: The note does not say what reach returns." in question.text
    assert f'Choose "{ACCEPT_AS_IS}"' in question.text
    last = [each for each in attempts(store, run_id) if each.review is None][-1]
    assert last.state is AttemptState.SUBMITTED
    store.answer_question(question, ACCEPT_AS_IS, OWNER, clock())
    again: list[Judging] = []
    done = carry(*seam(store), run_id, judging(again, script, store), clock)
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    assert done.state is RunState.PUBLISHING
    accepted = [each for each in attempts(store, run_id) if each.state is AttemptState.ACCEPTED]
    assert last.attempt_id in {each.attempt_id for each in accepted}
    assert not any(a.task.id == "api" for a in again[0].worked)
    assert again[0].reviews == []


def test_stopping_at_the_owner_question_fails_the_task(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = scripted(REJECT, REJECT, REJECT, seconds=(SECOND, SECOND))
    run_id, _, _ = run_once(repo, store, clock, script)
    (question,) = (each for each in store.questions(run_id) if each.pending)
    store.answer_question(question, STOP, OWNER, clock())
    carry(*seam(store), run_id, judging([], script, store), clock)
    assert states(store, run_id)["api"] is TaskState.FAILED
    kept = [each for each in attempts(store, run_id) if each.review is None]
    assert kept[-1].state is AttemptState.CANCELLED


class Malformed(Judging):
    """Answers the first review with text that is not a verdict, then plays the script."""

    def __init__(self, *args: Any, answer: Callable[[], Any]) -> None:
        super().__init__(*args)
        self._answer = answer
        self._tried = False

    def review(self, assignment: Assignment) -> ReviewVerdict:
        if not self._tried:
            self._tried = True
            self.reviews.append(assignment)
            return self._answer()  # type: ignore[no-any-return]
        return super().review(assignment)


def malformed_json() -> Any:
    return ReviewVerdict.model_validate_json('{"verdict": "approve", "findings": [')


def not_a_verdict() -> Any:
    return "approve"


@pytest.mark.parametrize("answer", [malformed_json, not_a_verdict])
def test_a_review_that_does_not_return_a_verdict_is_a_failed_review_and_never_an_approval(
    repo: Repo, store: LocalStore, clock: Clock, answer: Callable[[], Any]
) -> None:
    script = scripted(APPROVE)
    run_id = submit_change(repo, store)

    def make(workspace: Workspace) -> Worker:
        return Malformed(workspace, script, file_evidence(store), answer=answer)

    carry(*seam(store), run_id, make, clock)
    work, failed, *rest = attempts(store, run_id)
    assert failed.state is AttemptState.CRASHED
    assert failed.failure_category is FailureCategory.INFRASTRUCTURE
    assert failed.review.verdict is None
    assert reviewing.REVIEW_FAILED in failed.detail
    assert work.state is AttemptState.ACCEPTED
    assert [each.review.verdict for each in rest if each.review] == [APPROVE]
    assert states(store, run_id)["api"] is TaskState.ACCEPTED


def test_a_review_that_keeps_failing_never_accepts_the_candidate(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, _, _ = run_once(repo, store, clock, scripted())
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert all(
        each.state is not AttemptState.ACCEPTED
        for each in attempts(store, run_id)
        if each.review is None
    )


def test_each_review_is_charged_to_the_task_beside_its_attempts(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, _, _ = run_once(repo, store, clock, scripted(APPROVE))
    spent = Decimal(0)
    for each in attempts(store, run_id):
        found = file_evidence(store).read_one(run_id, each.task_id, each.attempt_id)
        assert found is not None
        assert found.body is not None
        spent += Decimal(json.loads(found.body)["ledger_usd"])
    assert spent == Decimal("0.025")
    assert [each.attempt_id for each in attempts(store, run_id)] == ["api-1", "api-2"]


def test_a_held_out_check_reaches_the_reviewer_only_as_an_id_and_a_result(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    def change(directory: Path) -> None:
        text = (directory / "run.yaml").read_text().replace('"1.0"', '"1.5"', 1)
        text = text.replace(
            "acceptance_checks: [api-has-reach, api-held-out, api-no-overlay]",
            "acceptance_checks: [api-has-reach, api-held-out, api-no-overlay, api-snapshot]\n"
            "    change: true",
        )
        (directory / "run.yaml").write_text(text)

    def checks(data: dict[str, Any]) -> None:
        with_snapshot(data)

    second = SCRIPT.tasks["api"][1]
    repo.write("table.diff", DIFF.replace("start\n", "start: the sink, the source and the loop\n"))
    repo.commit("add the expected diff")
    directory = prepare_held_out(repo, checks, held=change)
    run_id = submit(directory, store, store, OWNER, clock()).run.run_id
    steps = (*SCRIPT.tasks["api"], Step(summary="a review ran here"), second)
    script = SCRIPT.model_copy(
        update={"tasks": {"api": steps}, "reviews": {"api": (REJECT, APPROVE)}}
    )
    kept: list[Judging] = []
    carry(*seam(store), run_id, judging(kept, script, store), clock, scripted=True)
    (first, *_) = kept[0].reviews
    assert "- api-held-out: passed" in first.showing
    assert SECRET not in first.showing
    assert "hidden.sh" not in first.showing
    assert all(HIDDEN not in tree for tree in kept[0].review_trees)
    assert all(
        SECRET.encode() not in data for tree in kept[0].review_trees for data in tree.values()
    )
    told = [line for entry in kept[0].worked[-1].feedback for line in entry.lines]
    assert SECRET not in "\n".join(told)


def test_the_status_shows_the_level_of_the_task_and_what_each_review_found(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = scripted(REJECT, APPROVE, seconds=(SECOND,))
    run_id, _, _ = run_once(repo, store, clock, script)
    report = build(store, store, file_evidence(store), run_id)
    (task,) = [item for item in report["tasks"] if item["id"] == "api"]
    assert task["change"] is True
    assert all("change" not in item for item in report["tasks"] if item["id"] != "api")
    shown = status(report).splitlines()
    assert "    change: reviewed on acceptance" in shown
    assert "    review of api-1 by claude-opus-5-5: rejected" in shown
    assert "      src/api.txt:1: The note does not say what reach returns." in shown
    assert "    review of api-3 by claude-opus-5-5: approved" in shown
