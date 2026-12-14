"""Giving a task a hint, the way the command line and the API both do it."""

from datetime import datetime

from relay_domain.events import Actor
from relay_domain.hints import Hint, HintRefusedError, checked, new_id, open_for_hints
from relay_store.inputs import Inputs
from relay_store.plans import every_task, plans_of
from relay_store.records import Records


def give(
    records: Records,
    inputs: Inputs,
    run_id: str,
    task_id: str,
    text: str,
    actor: Actor,
    at: datetime,
) -> Hint:
    """Store the hint for a task of the run. Raises HintRefusedError when the text cannot be a
    hint, the run has no such task, or the task takes no more work."""
    cleaned = checked(text)
    run = records.run(run_id)
    manifest = inputs.manifest(run.input_revision)
    known = {task.id for task in every_task(manifest, plans_of(manifest, records, run_id))}
    if task_id not in known:
        raise HintRefusedError("unknown_task", f"Run {run_id} has no task {task_id}.")
    state = next((t.state for t in records.tasks(run_id) if t.task_id == task_id), None)
    open_for_hints(task_id, state, run.state)
    hint = Hint(
        schema_version="1.0",
        hint_id=new_id(),
        run_id=run_id,
        task_id=task_id,
        text=cleaned,
        given_by=actor,
        given_at=at,
    )
    records.give_hint(hint)
    return hint
