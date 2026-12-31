"""The review of a change task's diff through the real controller and store, with the scripted
worker standing in for the model."""

import json
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from held_out_support import HIDDEN, SCRIPT, SECRET, prepare_held_out
from held_out_support import submit_held_out as submit_held_out
from slice_support import GOOD, OWNER, Clock, Metered, altered, states, submit_slice_to, write

from bundle_fixture import file_evidence, seam
from relay_cli.submit import submit
from relay_controller import reviewing
from relay_controller.crashes import DISK_FULL_ATTEMPT
from relay_controller.local import _Session, carry
from relay_controller.scripted import ModelDeniedError, OutageError, Script, Step
from relay_controller.session import RetryError
from relay_controller.worker import Assignment, AttemptHeldError, ReviewCappedError, Worker
from relay_controller.workspace import Workspace
from relay_domain.questions import ACCEPT_AS_IS, STOP, TRY_AGAIN
from relay_domain.review import REVIEW_REJECTED, ReviewVerdict
from relay_domain.routes import TOP_CODE_1
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.gitio import GitError
from relay_store.hinting import give
from relay_store.local import LocalStore
from relay_store.report import build, status
from relay_store.summary import summarise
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

    def __init__(
        self,
        workspace: Workspace,
        script: Script,
        evidence: Any,
        failures: tuple[BaseException | None, ...] = (),
        refused: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(evidence, script, workspace, refused=refused)
        self.failures = list(failures)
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
        if self.failures and (failure := self.failures.pop(0)) is not None:
            if assignment.attempt_id in self.refused:
                self._leave(assignment)
                raise ReviewCappedError("the budget is spent")
            if isinstance(failure, OutageError | ModelDeniedError):
                self._leave(assignment)
            raise failure
        found = super().review(assignment)
        self._leave(assignment)
        return found


def judging(
    kept: list[Judging], script: Script, store: LocalStore, **options: Any
) -> Callable[[Workspace], Worker]:
    def make(workspace: Workspace) -> Worker:
        made = Judging(workspace, script, file_evidence(store), **options)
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
    assert review.route_policy == TOP_CODE_1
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
    assert given.route_policy == TOP_CODE_1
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
    assert "The review did not pass task api 3 times." in question.text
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
    (record,) = [each for each in store.tasks(run_id) if each.task_id == "api"]
    assert last.result is not None
    assert record.accepted_commit == last.result.candidate_commit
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
    assert "    review of api-1 by claude-opus-5-5: did not pass" in shown
    assert "      src/api.txt:1: The note does not say what reach returns." in shown
    assert "    review of api-3 by claude-opus-5-5: approved" in shown


def several(*verdicts: ReviewVerdict) -> Script:
    """The api task writes the right text each time it works, with a filler after each review."""
    good = GOOD.tasks["api"][0]
    filler = Step(summary="a review ran here")
    steps = tuple(step for _ in verdicts for step in (good, filler))
    return GOOD.model_copy(
        update={"tasks": {**GOOD.tasks, "api": steps}, "reviews": {"api": verdicts}}
    )


def api_record(store: LocalStore, run_id: str) -> Any:
    (found,) = [each for each in store.tasks(run_id) if each.task_id == "api"]
    return found


def test_a_rejection_spends_no_semantic_attempt_so_a_limit_of_one_still_reaches_approval(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    repo.write("table.diff", DIFF)
    repo.commit("add the expected diff")

    def one(run: dict[str, Any]) -> None:
        as_change(run)
        run["execution"]["max_semantic_attempts_per_task"] = 1

    run_id = submit_slice_to(repo, store, store, one, with_snapshot)
    kept: list[Judging] = []
    carry(*seam(store), run_id, judging(kept, several(REJECT, APPROVE), store), clock)
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    assert api_record(store, run_id).semantic_attempts == 0


def test_two_rejections_after_a_failed_check_still_reach_the_owner_question(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    good = GOOD.tasks["api"][0]
    wrong = write("src/api.txt", "something else\n", summary="the wrong text")
    filler = Step(summary="a review ran here")
    steps = (wrong, good, filler, good, filler, good, filler)
    script = GOOD.model_copy(
        update={
            "tasks": {**GOOD.tasks, "api": steps},
            "reviews": {"api": (REJECT, REJECT, REJECT)},
        }
    )
    run_id, _, done = run_once(repo, store, clock, script)
    assert done.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert api_record(store, run_id).semantic_attempts == 1
    (question,) = (each for each in store.questions(run_id) if each.pending)
    assert "The review did not pass task api 3 times." in question.text


def test_another_answer_becomes_a_hint_and_the_count_starts_again(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = several(*([REJECT] * 6))
    run_id, _, _ = run_once(repo, store, clock, script)
    (first,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(first, "Say what reach returns.", OWNER, clock())
    again: list[Judging] = []
    done = carry(*seam(store), run_id, judging(again, script, store), clock)
    assert done.state is RunState.NEEDS_INPUT
    assert again[0].worked[0].hints == ("Say what reach returns.",)
    assert again[0].worked[1].hints == ()
    asked = store.questions(run_id)
    assert len(asked) == 2
    assert [each.pending for each in asked] == [False, True]
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.CANCELLED


def test_a_review_held_back_returns_the_task_to_ready_and_counts_no_retry(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = several(APPROVE)
    run_id = submit_change(repo, store)
    held = (AttemptHeldError("the host stopped before the attempt finished"),)
    kept: list[Judging] = []
    carry(*seam(store), run_id, judging(kept, script, store, failures=held), clock)
    work, cancelled, *rest = attempts(store, run_id)
    assert cancelled.state is AttemptState.CANCELLED
    assert api_record(store, run_id).infrastructure_retries == 0
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    assert rest[-1].review.verdict == APPROVE
    assert work.state is AttemptState.ACCEPTED


def test_an_outage_during_a_review_waits_for_the_provider_and_counts_no_retry(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_change(repo, store)
    down = (OutageError("the provider is away"),)
    with pytest.raises(RetryError, match="the provider is away"):
        carry(*seam(store), run_id, judging([], several(APPROVE), store, failures=down), clock)
    work, cancelled = attempts(store, run_id)
    assert (work.state, cancelled.state) == (AttemptState.SUBMITTED, AttemptState.CANCELLED)
    assert states(store, run_id)["api"] is TaskState.READY
    assert api_record(store, run_id).infrastructure_retries == 0


def test_a_budget_that_runs_out_during_the_review_ends_the_task_like_a_work_attempt(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_change(repo, store)
    refusal = (ReviewCappedError("the budget is spent"),)
    carry(
        *seam(store),
        run_id,
        judging([], several(APPROVE), store, failures=refusal, refused=frozenset({"api-2"})),
        clock,
    )
    work, review = attempts(store, run_id)
    assert work.state is AttemptState.REJECTED
    assert work.failure_category is FailureCategory.SEMANTIC
    assert "the model budget ran out during the review" in work.detail
    assert review.state is AttemptState.CRASHED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert api_record(store, run_id).semantic_attempts == 1


def test_a_review_that_was_open_when_the_controller_stopped_is_closed_as_crashed(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_change(repo, store)
    script = several(APPROVE)
    with pytest.raises(KeyboardInterrupt):
        carry(
            *seam(store),
            run_id,
            judging([], script, store, failures=(KeyboardInterrupt(),)),
            clock,
        )
    open_review = attempts(store, run_id)[1]
    assert open_review.state is AttemptState.RUNNING
    carry(*seam(store), run_id, judging([], script, store), clock)
    closed = attempts(store, run_id)[1]
    assert closed.state is AttemptState.CRASHED
    assert "stopped while this review was open" in closed.detail
    assert states(store, run_id)["api"] is TaskState.ACCEPTED


def test_a_candidate_that_git_cannot_export_opens_no_review_attempt(
    repo: Repo, store: LocalStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Workspace.export
    seen: list[str] = []

    def export(self: Workspace, commit: str, name: str) -> Any:
        if name.startswith("api-") and not seen:
            seen.append(name)
            raise GitError("the commit could not be read")
        return real(self, commit, name)

    monkeypatch.setattr(Workspace, "export", export)
    run_id = submit_change(repo, store)
    good = GOOD.tasks["api"][0]
    script = GOOD.model_copy(
        update={"tasks": {**GOOD.tasks, "api": (good, good)}, "reviews": {"api": (APPROVE,)}}
    )
    carry(*seam(store), run_id, judging([], script, store), clock)
    assert seen
    first, *_rest = attempts(store, run_id)
    assert first.review is None
    assert first.state is AttemptState.REJECTED
    assert "git could not process the change" in first.detail
    assert states(store, run_id)["api"] is TaskState.ACCEPTED


@pytest.mark.parametrize(
    "failure", [OutageError("the provider is away"), ModelDeniedError("no access")]
)
def test_a_cancelled_review_keeps_its_spend_in_the_run_total(
    repo: Repo, store: LocalStore, clock: Clock, failure: Exception
) -> None:
    run_id = submit_change(repo, store)
    with pytest.raises(RetryError):
        carry(
            *seam(store),
            run_id,
            judging([], several(APPROVE), store, failures=(failure,)),
            clock,
        )
    assert states(store, run_id)["api"] is TaskState.READY
    assert api_record(store, run_id).infrastructure_retries == 0
    assert attempts(store, run_id)[1].state is AttemptState.CANCELLED
    assert summarise(store, file_evidence(store), run_id).settled_usd == Decimal("0.025")


def test_a_review_held_for_a_full_disk_again_and_again_ends_the_task(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_change(repo, store)
    full = tuple(AttemptHeldError(DISK_FULL_ATTEMPT) for _ in range(8))
    kept: list[Judging] = []
    carry(
        *seam(store), run_id, judging(kept, several(*([APPROVE] * 8)), store, failures=full), clock
    )
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert 4 <= len(kept[0].reviews) < 8
    assert all(
        each.review is None or each.review.verdict is None for each in attempts(store, run_id)
    )


def test_a_kept_candidate_the_owner_asks_to_try_again_is_checked_and_reviewed_without_a_hint(
    repo: Repo, store: LocalStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = _Session._verify
    seen: list[str] = []

    def verify(self: _Session, record: Any, task: Any, attempt: Any, result: Any) -> None:
        if not seen:
            seen.append(attempt.attempt_id)
            record = self._move(record, TaskState.VERIFYING, "a candidate was produced")
            self._block_kept(record, "the sandbox is not available")
            return
        real(self, record, task, attempt, result)

    monkeypatch.setattr(_Session, "_verify", verify)
    run_id = submit_change(repo, store)
    script = several(APPROVE)
    done = carry(*seam(store), run_id, judging([], script, store), clock)
    assert done.state is RunState.NEEDS_INPUT
    (question,) = [each for each in store.questions(run_id) if each.pending]
    assert question.choices == (TRY_AGAIN, STOP)
    store.answer_question(question, TRY_AGAIN, OWNER, clock())
    done = carry(*seam(store), run_id, judging([], script, store), clock)
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    work, review = attempts(store, run_id)
    assert (work.attempt_id, work.state) == (seen[0], AttemptState.ACCEPTED)
    assert review.review is not None
    assert review.review.subject == work.attempt_id
    assert store.hints(run_id) == ()


def raising_fallback(repo: Repo, store: LocalStore, clock: Clock) -> tuple[str, Script]:
    script = several(*([REJECT] * 3), APPROVE)
    run_id, _, _ = run_once(repo, store, clock, script)
    return run_id, script


def test_a_hint_given_before_a_crash_is_not_given_twice_and_the_candidate_is_set_aside(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, script = raising_fallback(repo, store, clock)
    (question,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(question, "Say what reach returns.", OWNER, clock())
    give(store, store, run_id, "api", "Say what reach returns.", OWNER, clock())
    again: list[Judging] = []
    carry(*seam(store), run_id, judging(again, script, store), clock)
    assert [hint.text for hint in store.hints(run_id)] == ["Say what reach returns."]
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.CANCELLED


def test_an_answer_that_cannot_be_a_hint_cancels_nothing_and_asks_again(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, script = raising_fallback(repo, store, clock)
    (question,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(question, "   ", OWNER, clock())
    done = carry(*seam(store), run_id, judging([], script, store), clock)
    assert done.state is RunState.NEEDS_INPUT
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.SUBMITTED
    assert store.hints(run_id) == ()
    pending = [each for each in store.questions(run_id) if each.pending]
    assert len(pending) == 1
    assert "could not be passed on as a hint" in pending[0].text


def test_a_valid_answer_to_the_second_question_is_the_one_that_counts(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, script = raising_fallback(repo, store, clock)
    (first,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(first, "   ", OWNER, clock())
    carry(*seam(store), run_id, judging([], script, store), clock)
    (second,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(second, "Say what reach returns.", OWNER, clock())
    final = script.model_copy(update={"reviews": {"api": (APPROVE,)}})
    carry(*seam(store), run_id, judging([], final, store), clock)
    assert [hint.text for hint in store.hints(run_id)] == ["Say what reach returns."]
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.CANCELLED
    assert len(store.questions(run_id)) == 2
    assert states(store, run_id)["api"] is TaskState.ACCEPTED


def test_accepting_it_as_it_is_on_the_second_question_accepts_the_candidate(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, script = raising_fallback(repo, store, clock)
    (first,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(first, "   ", OWNER, clock())
    carry(*seam(store), run_id, judging([], script, store), clock)
    (second,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(second, ACCEPT_AS_IS, OWNER, clock())
    carry(*seam(store), run_id, judging([], script, store), clock)
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.ACCEPTED
    assert api_record(store, run_id).accepted_commit == worked[2].result.candidate_commit
    assert store.hints(run_id) == ()
    assert len(store.questions(run_id)) == 2


def test_equal_answer_stamps_go_to_the_question_asked_later(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, script = raising_fallback(repo, store, clock)
    (first,) = [each for each in store.questions(run_id) if each.pending]
    stamp = clock()
    store.answer_question(first, "   ", OWNER, stamp)
    carry(*seam(store), run_id, judging([], script, store), clock)
    (second,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(second, ACCEPT_AS_IS, OWNER, stamp)
    carry(*seam(store), run_id, judging([], script, store), clock)
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.ACCEPTED
    assert store.hints(run_id) == ()


def test_a_client_clock_behind_the_first_answer_still_makes_the_later_question_count(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id, script = raising_fallback(repo, store, clock)
    (first,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(first, "   ", OWNER, clock() + timedelta(hours=1))
    carry(*seam(store), run_id, judging([], script, store), clock)
    (second,) = [each for each in store.questions(run_id) if each.pending]
    store.answer_question(second, ACCEPT_AS_IS, OWNER, clock())
    carry(*seam(store), run_id, judging([], script, store), clock)
    worked = [each for each in attempts(store, run_id) if each.review is None]
    assert worked[2].state is AttemptState.ACCEPTED
    assert store.hints(run_id) == ()


def test_a_disk_hold_does_not_outlive_the_third_rejection(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit_change(repo, store)
    held = (None, None, AttemptHeldError(DISK_FULL_ATTEMPT))
    carry(
        *seam(store),
        run_id,
        judging([], several(*([REJECT] * 3)), store, failures=held),
        clock,
    )
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert api_record(store, run_id).disk_holds == 0


class Racing(Judging):
    """Lands another task's change on the run branch while the first review is held."""

    def __init__(self, *args: Any, store: LocalStore, **options: Any) -> None:
        super().__init__(*args, **options)
        self.store = store
        self.workspace = args[0]

    def review(self, assignment: Assignment) -> ReviewVerdict:
        if not self.reviews:
            current = self.store.candidate(assignment.run_id)
            assert current is not None
            tree = self.workspace.checkout(current.head, "race")
            (tree / "src" / "api.txt").write_text("another task says reach differently\n")
            other = self.workspace.commit_all(tree, "race")
            self.workspace.remove(tree)
            head = self.workspace.merge(current.head, other, "race")
            assert head is not None
            self.store.save_candidate(current.model_copy(update={"head": head}))
        return super().review(assignment)


@pytest.fixture
def counts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The disk-hold count of the api task each time its candidate is judged."""
    seen: list[int] = []
    judge = _Session._judge

    def watch(self: _Session, record: Any, *rest: Any) -> None:
        if record.task_id == "api":
            seen.append(record.disk_holds)
        judge(self, record, *rest)

    monkeypatch.setattr(_Session, "_judge", watch)
    return seen


def test_a_merge_conflict_after_a_held_review_leaves_no_disk_hold(
    repo: Repo, store: LocalStore, clock: Clock, counts: list[int]
) -> None:
    run_id = submit_change(repo, store)
    held = (AttemptHeldError(DISK_FULL_ATTEMPT),)

    def make(workspace: Workspace) -> Worker:
        return Racing(workspace, several(APPROVE), file_evidence(store), failures=held, store=store)

    done = carry(*seam(store), run_id, make, clock)
    assert counts == [0, 1]
    assert done.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert "conflicts with the run branch" in api_record(store, run_id).blocker
    assert api_record(store, run_id).disk_holds == 0


def test_a_change_accepted_after_a_held_review_leaves_no_disk_hold(
    repo: Repo, store: LocalStore, clock: Clock, counts: list[int]
) -> None:
    run_id = submit_change(repo, store)
    held = (AttemptHeldError(DISK_FULL_ATTEMPT),)
    carry(*seam(store), run_id, judging([], several(APPROVE), store, failures=held), clock)
    assert counts == [0, 1]
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    assert api_record(store, run_id).disk_holds == 0


class HeldWork(Judging):
    """Holds the first work attempt for a full disk."""

    def work(self, assignment: Assignment) -> Any:
        if not self.worked:
            self.worked.append(assignment)
            self._leave(assignment)
            raise AttemptHeldError(DISK_FULL_ATTEMPT)
        return super().work(assignment)


def test_a_handoff_error_after_a_held_attempt_blocks_with_no_disk_hold(
    repo: Repo, store: LocalStore, clock: Clock, counts: list[int]
) -> None:
    repo.write("table.diff", DIFF.replace("nothing yet", "something else"))
    repo.commit("add an expected diff that does not apply")
    run_id = submit_slice_to(repo, store, store, as_change, with_snapshot)

    def make(workspace: Workspace) -> Worker:
        return HeldWork(workspace, altered(api=GOOD.tasks["api"] * 3), file_evidence(store))

    carry(*seam(store), run_id, make, clock)
    assert counts == [1]
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert api_record(store, run_id).disk_holds == 0


def test_a_git_error_at_the_merge_after_a_held_review_leaves_no_disk_hold(
    repo: Repo, store: LocalStore, clock: Clock, counts: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Workspace.merge
    merges: list[str] = []

    def merge(self: Workspace, onto: str, commit: str, message: str) -> str | None:
        if message == "relay: integrate api":
            merges.append(commit)
            if len(merges) == 2:
                raise GitError("the merge could not be written")
        return real(self, onto, commit, message)

    monkeypatch.setattr(Workspace, "merge", merge)
    run_id = submit_change(repo, store)
    held = (AttemptHeldError(DISK_FULL_ATTEMPT),)
    script = several(APPROVE, APPROVE)
    carry(*seam(store), run_id, judging([], script, store, failures=held), clock)
    assert counts[:3] == [0, 1, 0]
    assert api_record(store, run_id).disk_holds == 0
