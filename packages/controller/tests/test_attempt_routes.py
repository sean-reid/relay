from typing import Any

from slice_support import Clock, Submit, altered, write

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker
from relay_controller.worker import Assignment
from relay_domain.results import TaskResult
from relay_domain.states import RunState
from relay_store.local import LocalStore


def api_only(run: dict[str, Any]) -> None:
    run["tasks"] = run["tasks"][:1]
    run["tasks"][0]["route_policy"] = "top-code@1"


def checks_that_pass_anywhere(checks: dict[str, Any]) -> None:
    for check in checks["checks"]:
        check["argv"] = ["true"]


def test_a_normal_run_records_the_policy_and_rung_of_each_attempt_and_hands_them_to_the_worker(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    seen: list[tuple[str, str, int]] = []

    class Recording(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            seen.append((assignment.attempt_id, assignment.route_policy, assignment.rung))
            return super().work(assignment)

    script = altered(api=(write("src/api.txt", "reach\n"),))
    run_id = submit_slice(manifest=api_only, acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, lambda w: Recording(script, w.commit_all), clock)
    assert run.state is RunState.PUBLISHING
    (attempt,) = store.attempts(run_id, "api")
    assert (attempt.route_policy, attempt.rung) == ("top-code@1", 0)
    assert seen == [(attempt.attempt_id, "top-code@1", 0)]
    (task,) = store.tasks(run_id)
    assert task.rung == 0
