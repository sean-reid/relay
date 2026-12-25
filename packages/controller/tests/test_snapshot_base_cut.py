"""A snapshot check whose base run keeps timing out, through the controller's loop: the worker
is not blamed, the task retries as infrastructure, and it ends when the retries do."""

from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, api, default_limits, go
from kept_support import SCOPES, finishing
from prove_support import replace
from question_support import Ticking
from slice_support import GOOD, altered, init_repo, submit_local_slice

from bundle_fixture import seam
from relay_controller.check_result import Executed, Fault, limit_line
from relay_controller.checks import LOCAL
from relay_controller.local import carry
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

DIFF = "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n+reach\n"
SCRIPT = altered(api=GOOD.tasks["api"] * 10)


class BaseTimesOut:
    """The local runner, except that a snapshot check's second run, the base tree's, times out."""

    def __init__(self) -> None:
        self.calls = 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        if definition.expected_diff is None:
            return LOCAL.execute(definition, tree, log)
        self.calls += 1
        if self.calls % 2:
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return Executed(CheckOutcome.INCONCLUSIVE, None, limit_line(5), Fault.TIMED_OUT)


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


def limits(retries: int) -> Any:
    def edit(run: dict[str, Any]) -> None:
        default_limits(run)
        run["execution"]["max_infrastructure_retries"] = retries

    return edit


def submitted(repo: Repo, store: LocalStore, retries: int) -> str:
    repo.write("expected.diff", DIFF)
    repo.commit("add the expected diff")
    return submit_local_slice(repo, store, limits(retries), acceptance)


@pytest.mark.parametrize("retries", [0, 2])
def test_a_base_run_that_keeps_timing_out_retries_then_fails_the_task(
    store: LocalStore, repo: Repo, retries: int
) -> None:
    run_id, clock = submitted(repo, store, retries), Ticking()
    go(store, run_id, clock, SCRIPT, runner=BaseTimesOut())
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
    run_id, clock = submitted(repo, store, 2), Ticking()
    runner = BaseTimesOut()
    for _ in range(6):
        clock.wait(HOUR2)
        go(store, run_id, clock, SCRIPT, runner=runner, enduring=True)
    found = api(store, run_id)
    assert (found.state, found.attempts) == (TaskState.BLOCKED, 3)
    assert "cut short in the last 3 attempts" in found.blocker
    assert "timed out on the base tree" in found.blocker


def test_a_kept_candidate_whose_base_run_keeps_timing_out_fails_when_the_retries_end(
    tmp_path: Path,
) -> None:
    store = LocalStore(tmp_path / "kept")
    run_id = submitted(init_repo(tmp_path / "kept-repo"), store, 1)
    worker = finishing(SCOPES["task"])
    carry(
        *seam(store),
        run_id,
        lambda workspace: worker(workspace, store, altered(api=(GOOD.tasks["api"][0],))),
        Ticking(),
        runner=BaseTimesOut(),
    )
    found = api(store, run_id)
    assert (found.state, found.infrastructure_retries) == (TaskState.FAILED, 2)
    (attempt,) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.REJECTED
    assert attempt.failure_category is FailureCategory.INFRASTRUCTURE
