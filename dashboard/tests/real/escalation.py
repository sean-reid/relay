"""Runs whose tasks escalated, made by real carries with a worker that leaves what each attempt cost."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from seed import Seeder
from slice_support import GOOD, altered, write

from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.evidence import Evidence
from relay_domain.money import format_usd, to_nanos
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import TaskState

MODELS = {0: "sonnet", 1: "opus"}
EFFORTS = {0: "medium", 1: "high"}
MINUTE = timedelta(minutes=1)
GAVE_UP = Step(status=ResultStatus.FAILED, summary="could not do it")
API_OK = GOOD.tasks["api"][0]


def _block(task_budget: str, pool: str) -> Callable[[dict[str, Any]], None]:
    def edit(manifest: dict[str, Any]) -> None:
        manifest["execution"]["max_semantic_attempts_per_task"] = 1
        manifest["execution"]["escalation"] = {
            "to": "top-code@1",
            "task_budget_usd": task_budget,
            "max_attempts": 2,
        }
        manifest["budget"]["escalation_model_usd"] = pool

    return edit


class Spending(ScriptedWorker):
    """Plays the script and leaves an evidence object for each attempt, dearer on rung 1."""

    def __init__(
        self, seeder: Seeder, script: Script, workspace: Workspace, cost: dict[int, str]
    ) -> None:
        super().__init__(script, workspace.commit_all)
        self.seeder, self.cost = seeder, cost

    def work(self, assignment: Assignment) -> TaskResult:
        result = super().work(assignment)
        rung = assignment.rung
        nanos = to_nanos(Decimal(self.cost[rung]))
        body = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            rung=rung,
            model=MODELS[rung],
            effort=EFFORTS[rung],
            max_output_tokens=4000,
            max_turns=20,
            outcome="candidate",
            month=datetime.now(UTC).strftime("%Y-%m"),
            turns=5,
            requests=3,
            input_tokens=40792,
            output_tokens=3058,
            ledger_nanos=nanos,
            ledger_usd=format_usd(Decimal(nanos).scaleb(-9)),
        )
        self.seeder.backend.evidence.write(
            assignment.run_id,
            assignment.task.id,
            assignment.attempt_id,
            body.model_dump_json().encode(),
        )
        return result


def _workers(seeder: Seeder, script: Script, cost: dict[int, str]) -> Callable[[Workspace], Worker]:
    return lambda workspace: Spending(seeder, script, workspace, cost)


def seed(seeder: Seeder) -> dict[str, str]:
    """Two runs: api turned down on rung 0 and accepted on rung 1 with the pool partly spent; and
    one whose api spent most of a small pool on rung 1, so cli failed on rung 0 with no room."""
    now = datetime.now(UTC)
    wrong = write("src/api.txt", "nothing useful\n")
    partly_script = altered(api=(wrong, API_OK))
    partly = seeder.carried(
        "escalated-api",
        now - 20 * MINUTE,
        partly_script,
        edit=_block("4.00", "8.00"),
        worker=_workers(seeder, partly_script, {0: "0.4100", 1: "1.7500"}),
    )
    spent_script = altered(api=(wrong, API_OK), cli=(GAVE_UP,))
    spent = seeder.carried(
        "pool-spent",
        now - 10 * MINUTE,
        spent_script,
        edit=_block("4.00", "6.00"),
        worker=_workers(seeder, spent_script, {0: "0.4100", 1: "3.5000"}),
    )
    records = seeder.backend.records
    for run in (partly, spent):
        seeder.summarise(run.run_id)
    tasks = {t.task_id: t for t in records.tasks(spent.run_id)}
    assert (tasks["api"].state, tasks["api"].rung) == (TaskState.ACCEPTED, 1), tasks["api"]
    assert (tasks["cli"].state, tasks["cli"].rung) == (TaskState.FAILED, 0), tasks["cli"]
    assert "the escalation pool is spent" in tasks["cli"].blocker, tasks["cli"].blocker
    assert partly.run_id != spent.run_id
    return {"escalated": partly.run_id, "poolSpent": spent.run_id}
