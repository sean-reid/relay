"""A run whose worker hands in a candidate and is then refused funds, for the tests of what the controller does with it."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

from question_support import Ticking
from slice_support import GOOD, init_repo, submit_local_slice, write

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_domain.evidence import Evidence
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.scopes import escalated_scope, pool_scope, run_scope, task_scope
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore

GAVE_UP = Step(status=ResultStatus.FAILED, summary="could not do it")
WRONG = write("src/api.txt", "nothing useful\n")
RIGHT = GOOD.tasks["api"][0]
SPENT = "the task's budget is spent, so no attempt can follow"
LIMIT_SENTENCE = "the model budget ran out: the task's budget has a limit of 1 USD"


def api_only(
    escalation: bool, limit: int = 2, retries: int = 2
) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]
        run["execution"]["max_semantic_attempts_per_task"] = limit
        run["execution"].update(max_infrastructure_retries=retries, deadline_hours=720)
        if escalation:
            run["execution"]["escalation"] = {
                "to": "top-code@1",
                "task_budget_usd": "12.00",
                "max_attempts": 2,
            }
            run["budget"]["escalation_model_usd"] = "24.00"

    return edit


SCOPES: dict[str, Callable[[Assignment], str]] = {
    "task": lambda a: task_scope(a.run_id, a.task.id),
    "run": lambda a: run_scope(a.run_id),
    "pool": lambda a: pool_scope(a.run_id),
    "escalated": lambda a: escalated_scope(a.run_id, a.task.id),
}


def finishing(scope: Callable[[Assignment], str], rungs: tuple[int, ...] = (0,)) -> Any:
    """A worker whose attempts on `rungs` hand in what the script says and are refused funds by
    the scope the gateway would name, as the real worker leaves it in the attempt's evidence."""

    class Finished(ScriptedWorker):
        def __init__(self, workspace: Any, store: LocalStore, script: Any) -> None:
            super().__init__(script, workspace.commit_all)
            self.store = store

        def work(self, assignment: Assignment) -> TaskResult:
            result = super().work(assignment)
            if assignment.rung not in rungs or result.candidate_commit is None:
                return result
            item = Evidence(
                run_id=assignment.run_id,
                task_id=assignment.task.id,
                attempt_id=assignment.attempt_id,
                number=assignment.number,
                rung=assignment.rung,
                model="m",
                effort="high",
                max_output_tokens=1,
                max_turns=1,
                outcome="candidate",
                refusal_reason="funds",
                refusal_scope=scope(assignment),
                refusal_limit_usd="1",
            )
            FileEvidence(self.store.scratch).write(
                assignment.run_id,
                assignment.task.id,
                assignment.attempt_id,
                item.model_dump_json(exclude_defaults=True).encode(),
            )
            return result.model_copy(update={"budget_spent": True})

    return Finished


class Scene:
    def __init__(self, tmp_path: Path, edit: Callable[[dict[str, Any]], None], name: str = "s"):
        self.store = LocalStore(tmp_path / name)
        self.run_id = submit_local_slice(init_repo(tmp_path / f"{name}-repo"), self.store, edit)
        self.clock = Ticking()

    def carry(self, script: Any, worker: Any, **options: Any) -> Any:
        return carry(
            *seam(self.store),
            self.run_id,
            lambda workspace: worker(workspace, self.store, script),
            self.clock,
            **options,
        )

    def task(self) -> Any:
        (found,) = [t for t in self.store.tasks(self.run_id) if t.task_id == "api"]
        return found

    def attempts(self) -> Any:
        return self.store.attempts(self.run_id, "api")

    def rationales(self) -> list[str]:
        return [event.rationale for event in self.store.events(self.run_id)]


def scene(
    tmp_path: Path, escalation: bool = True, limit: int = 2, name: str = "s", retries: int = 2
) -> Scene:
    return Scene(tmp_path, api_only(escalation, limit, retries), name)
