"""A snapshot check whose base run is cut short, through the controller's loop: the worker is not
blamed, the task retries as infrastructure, and enduring mode stops at the bound."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, api, default_limits, go, interrupt_api
from kept_support import SCOPES, finishing
from prove_support import replace
from question_support import Ticking
from slice_support import GOOD, OWNER, altered, init_repo, submit_local_slice, write

from bundle_fixture import seam
from relay_controller.check_result import Executed, Fault, limit_line
from relay_controller.checks import LOCAL
from relay_controller.combine import UNJUDGED
from relay_controller.local import ControllerError, _Session, carry
from relay_controller.scripted import Step
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.results import ResultStatus
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

DIFF = "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n+reach(start) lists every state reachable from start\n"
RIGHT = GOOD.tasks["api"]
WRONG = write("src/api.txt", "nothing useful\n")
TIMED_OUT = Executed(CheckOutcome.INCONCLUSIVE, None, limit_line(5), Fault.TIMED_OUT)
KILLED = Executed(CheckOutcome.INCONCLUSIVE, -9, "killed by signal 9", Fault.SIGNALLED, 9)
UNSTARTABLE = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "no such program", Fault.UNSTARTABLE)
SETUP = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "setup exited 2", Fault.SETUP)


class BaseRuns:
    """The local runner, except that the snapshot check's runs alternate candidate, base, and each
    base run ends as the next of `results` says, or as it really does when that is None or the
    results have run out."""

    def __init__(self, *results: Executed | None) -> None:
        self.results = list(results)
        self.base = False

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        if definition.expected_diff is None:
            return LOCAL.execute(definition, tree, log)
        base, self.base = self.base, not self.base
        found = self.results.pop(0) if base and self.results else None
        if not base or found is None:
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return found


def acceptance(checks: dict[str, Any]) -> None:
    checks["schema_version"] = "1.2"
    replace(
        checks,
        "api-has-reach",
        adapter="snapshot",
        argv=["cat", "src/api.txt"],
        expected_diff="expected.diff",
        protected_paths=["expected.diff"],
    )


def limits(retries: int) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        default_limits(run)
        run["execution"]["max_infrastructure_retries"] = retries

    return edit


def submitted(repo: Repo, store: LocalStore, retries: int = 2) -> str:
    repo.write("expected.diff", DIFF)
    repo.commit("add the expected diff")
    return submit_local_slice(repo, store, limits(retries), acceptance)


def keep_going(
    store: LocalStore, run_id: str, clock: Ticking, script: Any, runner: Any, rounds: int = 8
) -> None:
    for _ in range(rounds):
        clock.wait(HOUR2)
        go(store, run_id, clock, script, runner=runner, enduring=True)


@pytest.mark.parametrize("retries", [0, 2])
def test_a_base_run_that_keeps_timing_out_retries_then_fails_the_task(
    store: LocalStore, repo: Repo, retries: int
) -> None:
    run_id, clock = submitted(repo, store, retries), Ticking()
    go(store, run_id, clock, altered(api=RIGHT * 10), runner=BaseRuns(*[TIMED_OUT] * 10))
    found = api(store, run_id)
    assert (found.state, found.infrastructure_retries) == (TaskState.FAILED, retries + 1)
    assert found.attempts == retries + 1
    assert "infrastructure retries ran out" in found.blocker
    assert "timed out on the base tree" in found.blocker
    for attempt in store.attempts(run_id, "api"):
        assert attempt.failure_category is FailureCategory.INFRASTRUCTURE


def test_enduring_mode_blocks_at_the_bound_instead_of_rerunning_the_worker(
    store: LocalStore, repo: Repo
) -> None:
    run_id, clock = submitted(repo, store), Ticking()
    keep_going(store, run_id, clock, altered(api=RIGHT * 10), BaseRuns(*[TIMED_OUT] * 10))
    found = api(store, run_id)
    assert (found.state, found.attempts, found.base_cuts) == (TaskState.BLOCKED, 3, 3)
    assert "cut short 3 times in a row" in found.blocker


def test_enduring_mode_blocks_a_kept_candidate_at_the_bound(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "kept")
    run_id, clock = submitted(init_repo(tmp_path / "kept-repo"), store), Ticking()
    worker = finishing(SCOPES["task"])
    runner = BaseRuns(*[TIMED_OUT] * 10)
    for _ in range(8):
        clock.wait(HOUR2)
        carry(
            *seam(store),
            run_id,
            lambda workspace: worker(workspace, store, altered(api=(RIGHT[0],))),
            clock,
            runner=runner,
            enduring=True,
        )
    found = api(store, run_id)
    assert (found.state, found.attempts, found.base_cuts) == (TaskState.BLOCKED, 1, 3)
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is not AttemptState.CANCELLED
    assert any(question.pending for question in store.questions(run_id))


def test_a_semantic_failure_between_two_cuts_resets_the_count(
    store: LocalStore, repo: Repo
) -> None:
    run_id, clock = submitted(repo, store), Ticking()
    script = altered(api=(*RIGHT, *RIGHT, WRONG, *RIGHT, *RIGHT, *RIGHT))
    runner = BaseRuns(TIMED_OUT, TIMED_OUT, None, TIMED_OUT, TIMED_OUT)
    keep_going(store, run_id, clock, script, runner)
    found = api(store, run_id)
    assert found.state is TaskState.ACCEPTED
    assert found.base_cuts == 0


def test_a_gave_up_attempt_between_two_cuts_resets_the_count(store: LocalStore, repo: Repo) -> None:
    run_id, clock = submitted(repo, store, 1), Ticking()
    gave_up = Step(status=ResultStatus.FAILED, summary="could not do it")
    script = altered(api=(*RIGHT, gave_up, *RIGHT, *RIGHT))
    keep_going(store, run_id, clock, script, BaseRuns(TIMED_OUT, TIMED_OUT))
    found = api(store, run_id)
    assert (found.state, found.base_cuts) == (TaskState.ACCEPTED, 0)


def test_a_cut_is_counted_when_the_controller_stops_between_rejecting_and_retrying(
    store: LocalStore, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submitted(repo, store, 1), Ticking()
    script, runner = altered(api=RIGHT * 4), BaseRuns(*[TIMED_OUT] * 4)
    keep_going(store, run_id, clock, script, runner, rounds=1)
    assert api(store, run_id).base_cuts == 1

    def stop(*args: Any, **named: Any) -> bool:
        raise KeyboardInterrupt

    clock.wait(HOUR2)
    with monkeypatch.context() as patched:
        patched.setattr(_Session, "_cut_too_often", stop)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, script, runner=runner, enduring=True)
    assert api(store, run_id).base_cuts == 1
    clock.wait(HOUR2)
    go(store, run_id, clock, script, runner=runner, enduring=True)
    found = api(store, run_id)
    assert (found.state, found.attempts, found.base_cuts) == (TaskState.BLOCKED, 2, 2)
    assert "cut short 2 times in a row" in found.blocker


class CombinedBaseTimesOut:
    """The local runner, except that the snapshot check's base run of the combined check times
    out every time."""

    def __init__(self) -> None:
        self.timeouts = 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        combined_base = tree.name.startswith("relay-combined-base-")
        if definition.expected_diff is None or not combined_base:
            return LOCAL.execute(definition, tree, log)
        self.timeouts += 1
        log.touch()
        return TIMED_OUT


def test_a_base_timeout_at_the_combined_check_retries_without_a_bound(
    store: LocalStore, repo: Repo
) -> None:
    run_id, clock = submitted(repo, store, 0), Ticking()
    runner = CombinedBaseTimesOut()
    for _ in range(3):
        clock.wait(HOUR2)
        with pytest.raises(ControllerError, match=UNJUDGED):
            go(store, run_id, clock, altered(api=RIGHT), runner=runner, enduring=True)
    assert runner.timeouts == 3
    assert store.run(run_id).state is RunState.VERIFYING


def test_a_crash_between_two_cuts_resets_the_count(
    store: LocalStore, repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, clock = submitted(repo, store), Ticking()
    script = altered(api=RIGHT * 8)
    runner = BaseRuns(TIMED_OUT, TIMED_OUT, TIMED_OUT, TIMED_OUT)
    keep_going(store, run_id, clock, script, runner, rounds=2)
    assert api(store, run_id).base_cuts == 2
    clock.wait(HOUR2)
    with monkeypatch.context() as patched:
        interrupt_api(patched)
        with pytest.raises(KeyboardInterrupt):
            go(store, run_id, clock, script, runner=runner, enduring=True)
    keep_going(store, run_id, clock, script, runner, rounds=2)
    found = api(store, run_id)
    assert found.state is not TaskState.BLOCKED
    assert found.base_cuts <= 2


def test_an_answered_question_resets_the_count(store: LocalStore, repo: Repo) -> None:
    run_id, clock = submitted(repo, store), Ticking()
    script = altered(api=RIGHT * 12)
    runner = BaseRuns(*[TIMED_OUT] * 12)
    keep_going(store, run_id, clock, script, runner)
    assert api(store, run_id).state is TaskState.BLOCKED
    (asked,) = store.questions(run_id)
    store.answer_question(asked, "try again", OWNER, clock())
    clock.wait(HOUR2)
    go(store, run_id, clock, script, runner=runner, enduring=True)
    found = api(store, run_id)
    assert (found.state, found.base_cuts) == (TaskState.READY, 1)


def test_a_killed_base_run_is_retried_and_never_blamed_on_the_worker(
    store: LocalStore, repo: Repo
) -> None:
    run_id, clock = submitted(repo, store, 1), Ticking()
    go(store, run_id, clock, altered(api=RIGHT * 4), runner=BaseRuns(*[KILLED] * 4))
    found = api(store, run_id)
    assert (found.state, found.infrastructure_retries) == (TaskState.FAILED, 2)
    assert "was killed on the base tree: killed by signal 9" in found.blocker
    for attempt in store.attempts(run_id, "api"):
        assert attempt.failure_category is FailureCategory.INFRASTRUCTURE


@pytest.mark.parametrize("fault", [UNSTARTABLE, SETUP], ids=["unstartable", "setup"])
@pytest.mark.parametrize("enduring", [True, False])
def test_a_base_run_that_cannot_start_blocks_the_task_at_once(
    store: LocalStore, repo: Repo, fault: Executed, enduring: bool
) -> None:
    run_id, clock = submitted(repo, store), Ticking()
    clock.wait(HOUR2)
    go(
        store,
        run_id,
        clock,
        altered(api=RIGHT * 4),
        runner=BaseRuns(fault),
        enduring=enduring,
    )
    found = api(store, run_id)
    assert (found.state, found.attempts, found.base_cuts) == (TaskState.BLOCKED, 1, 0)
    assert "handoff error: the command failed on the base tree" in found.blocker
