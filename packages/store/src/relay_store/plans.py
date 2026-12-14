"""The tasks a run has once its accepted plans are counted: the manifest's, and each plan's."""

from collections.abc import Sequence

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition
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


def added_of(
    manifest: RunManifest, acceptance: AcceptanceManifest, plans: dict[str, SplitPlan]
) -> dict[str, CheckDefinition]:
    """The checks the accepted plans add, derived from the approved checks of each split task."""
    by_id = {task.id: task for task in manifest.tasks}
    found: dict[str, CheckDefinition] = {}
    for task_id, plan in plans.items():
        approved = [acceptance.check(each) for each in by_id[task_id].acceptance_checks]
        found |= added_checks(plan, approved)
    return found
