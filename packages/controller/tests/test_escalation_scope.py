"""Only a task on a code tier cheaper than the target escalates; a documentation task never does."""

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from slice_support import GOOD, T0, altered, init_repo, scripted, submit_local_slice

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_domain.results import ResultStatus
from relay_domain.states import TaskState
from relay_store.local import LocalStore

GAVE_UP = Step(status=ResultStatus.FAILED, summary="could not do it")


def block(to: str = "top-code@1") -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        run["execution"]["max_semantic_attempts_per_task"] = 2
        run["execution"]["escalation"] = {"to": to, "task_budget_usd": "4.00", "max_attempts": 2}
        run["budget"]["escalation_model_usd"] = "24.00"

    return edit


def carried(
    tmp_path: Path, edit: Callable[[dict[str, Any]], None], script: Script
) -> tuple[LocalStore, str]:
    store = LocalStore(tmp_path / "store")
    run_id = submit_local_slice(init_repo(tmp_path / "repo"), store, edit)
    ticks = iter(range(1_000_000))

    def clock() -> datetime:
        return T0 + timedelta(seconds=next(ticks))

    carry(*seam(store), run_id, scripted(script), clock)
    return store, run_id


def task(store: LocalStore, run_id: str, task_id: str) -> Any:
    (found,) = [t for t in store.tasks(run_id) if t.task_id == task_id]
    return found


def test_a_documentation_task_runs_out_of_attempts_on_its_own_policy(tmp_path: Path) -> None:
    script = altered(guide=(GAVE_UP, GAVE_UP, GOOD.tasks["guide"][0]))
    store, run_id = carried(tmp_path, block(), script)
    guide = task(store, run_id, "guide")
    assert (guide.state, guide.rung) == (TaskState.FAILED, 0)
    attempts = store.attempts(run_id, "guide")
    assert [(a.number, a.rung, a.route_policy) for a in attempts] == [
        (1, 0, "grounded-writing@1"),
        (2, 0, "grounded-writing@1"),
    ]


def test_a_task_dearer_than_the_target_never_escalates_down(tmp_path: Path) -> None:
    def edit(run: dict[str, Any]) -> None:
        block("standard-code@1")(run)
        run["tasks"][0]["route_policy"] = "top-code@1"

    script = altered(api=(GAVE_UP, GAVE_UP, GOOD.tasks["api"][0]))
    store, run_id = carried(tmp_path, edit, script)
    api = task(store, run_id, "api")
    assert (api.state, api.rung) == (TaskState.FAILED, 0)
