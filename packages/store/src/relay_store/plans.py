"""The tasks a run has once its accepted plans are counted: the manifest's, and each plan's."""

from collections.abc import Sequence

from relay_domain.acceptance import CheckDefinition
from relay_domain.manifest import RunManifest, Task
from relay_domain.splitting import SplitPlan, added_checks, sub_tasks
from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord
from relay_store.records import Records


def accepted_plan(attempts: Sequence[AttemptRecord]) -> SplitPlan | None:
    """The plan an attempt of the task was accepted with, if any."""
    return next(
        (
            attempt.plan
            for attempt in attempts
            if attempt.plan is not None and attempt.state is AttemptState.ACCEPTED
        ),
        None,
    )


def plans_of(manifest: RunManifest, records: Records, run_id: str) -> dict[str, SplitPlan]:
    """The accepted plan of each task that has one, by the task's id."""
    found: dict[str, SplitPlan] = {}
    for task in manifest.tasks:
        if task.may_split and (plan := accepted_plan(records.attempts(run_id, task.id))):
            found[task.id] = plan
    return found


def every_task(manifest: RunManifest, plans: dict[str, SplitPlan]) -> tuple[Task, ...]:
    """The manifest's tasks in order, each followed by the sub-tasks of its plan."""
    tasks: list[Task] = []
    for task in manifest.tasks:
        tasks.append(task)
        if task.id in plans:
            tasks.extend(sub_tasks(task, plans[task.id]))
    return tuple(tasks)


def added_of(plans: dict[str, SplitPlan]) -> dict[str, CheckDefinition]:
    return {name: check for plan in plans.values() for name, check in added_checks(plan).items()}
