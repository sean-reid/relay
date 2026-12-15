"""Runs that take tasks over from an earlier run and one that split a task, made by real carries."""

import json
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any

from carry_support import installing
from seed import RETRIED, Seeder
from slice_support import GOOD, PLANNED, SLICE, SPLIT, Metered, metered

from relay_controller.scripted import Script
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.carry import CARRY_FILE
from relay_domain.results import TaskResult
from relay_domain.states import RunState, TaskState
from relay_store.evidence import EvidenceStore
from relay_store.local import FILES_DIR
from relay_store.s3_uploads import cache_path, inputs_prefix

MINUTE = timedelta(minutes=1)
WITHOUT_GUIDE = Script(tasks={name: steps for name, steps in GOOD.tasks.items() if name != "guide"})


def slower() -> dict[str, Any]:
    """The slice's checks with the first one's timeout changed, so the task it guards reopens."""
    checks: dict[str, Any] = json.loads((SLICE / "acceptance.json").read_text())
    checks["checks"][0]["timeout_seconds"] = 31
    return checks


def interrupted(evidence: EvidenceStore, seen: list[str]) -> Callable[[Workspace], Worker]:
    """A worker that plays the split script and ends the controller's pass when asked for the
    second sub-task, noting the run it was working."""

    class Stopping(Metered):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "api-state":
                seen.append(assignment.run_id)
                raise KeyboardInterrupt
            return super().work(assignment)

    return lambda workspace: Stopping(evidence, PLANNED, workspace)


def _damage_carry_record(seeder: Seeder, run_id: str) -> None:
    """Replace the stored carry record with bytes its index does not describe."""
    revision = seeder.backend.records.run(run_id).input_revision
    inputs = seeder.backend.inputs
    key = f"{inputs_prefix(revision)}{FILES_DIR}/{CARRY_FILE}"
    inputs.client.put_object(Bucket=inputs.bucket, Key=key, Body=b"{broken")
    cache_path(inputs.cache, revision, CARRY_FILE).unlink(missing_ok=True)


def seed(seeder: Seeder) -> dict[str, str]:
    """Runs: two tasks carried and the third run on its own; one whose changed check
    reopened two tasks, carried without a merge test; one whose changed install reopened all three
    when it started, with a rejected attempt whose commit was kept; one whose carry record is damaged; and a task that split, joined, beside one
    left splitting with its first sub-task accepted."""
    now = datetime.now(UTC)
    evidence = seeder.backend.evidence
    records = seeder.backend.records

    earlier = seeder.carried(
        "carry-source", now - 50 * MINUTE, WITHOUT_GUIDE, worker=metered(evidence, WITHOUT_GUIDE)
    )
    carrying = seeder.carried(
        "carry-target",
        now - 40 * MINUTE,
        GOOD,
        carry_from=earlier.run_id,
        worker=metered(evidence, GOOD),
    )
    whole = seeder.carried("reopen-source", now - 35 * MINUTE, GOOD, worker=metered(evidence, GOOD))
    reopening = seeder.carried(
        "reopen-target",
        now - 30 * MINUTE,
        GOOD,
        acceptance=slower(),
        carry_from=whole.run_id,
        merge_untried=True,
        worker=metered(evidence, GOOD),
    )
    started = seeder.carried(
        "reopen-start",
        now - 29 * MINUTE,
        RETRIED,
        carry_from=whole.run_id,
        dependencies=installing({"shell@project": "b" * 64}),
        worker=metered(evidence, RETRIED),
    )
    damaged = seeder.carried(
        "carry-damaged",
        now - 28 * MINUTE,
        GOOD,
        carry_from=whole.run_id,
        worker=metered(evidence, GOOD),
    )
    _damage_carry_record(seeder, damaged.run_id)
    split = seeder.carried(
        "split-slice",
        now - 25 * MINUTE,
        PLANNED,
        fixture=SPLIT,
        worker=metered(evidence, PLANNED),
    )
    midway: list[str] = []
    with suppress(KeyboardInterrupt):
        seeder.carried(
            "split-midway",
            now - 20 * MINUTE,
            PLANNED,
            fixture=SPLIT,
            worker=interrupted(evidence, midway),
        )
    (splitting,) = midway
    for run in (earlier, carrying, whole, reopening, started, damaged, split):
        seeder.summarise(run.run_id)
    seeder.summarise(splitting)

    states = {
        run: {task.task_id: task for task in records.tasks(run)}
        for run in (carrying.run_id, reopening.run_id, started.run_id, split.run_id, splitting)
    }
    assert carrying.state is RunState.PUBLISHING, carrying.state
    assert {n for n, t in states[carrying.run_id].items() if t.carried} == {"api", "cli"}
    assert {n for n, t in states[reopening.run_id].items() if t.carried} == {"cli"}, states
    assert all(t.carried is None and t.reopened for t in states[started.run_id].values()), states
    assert states[split.run_id]["api"].joined_by == "api-join"
    assert states[splitting]["api"].state is TaskState.SPLITTING, states[splitting]
    assert states[splitting]["api-reach"].state is TaskState.ACCEPTED, states[splitting]
    return {
        "carrying": carrying.run_id,
        "reopening": reopening.run_id,
        "started": started.run_id,
        "damaged": damaged.run_id,
        "split": split.run_id,
        "splitting": splitting,
    }
