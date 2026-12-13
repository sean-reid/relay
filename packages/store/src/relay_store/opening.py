"""Reading one attempt of a run with what opening it locally needs, and finding its bundle."""

from relay_domain.opening import OpenedAttempt, opened
from relay_domain.tasks import AttemptRecord, KeptBundle
from relay_store.carry import read_inputs
from relay_store.errors import NoBundleError, UnknownAttemptError
from relay_store.inputs import Inputs
from relay_store.records import Records


def find_attempt(records: Records, run_id: str, task_id: str, number: int | None) -> AttemptRecord:
    """Attempt `number` of the task, or its last when `number` is None."""
    found = records.attempts(run_id, task_id)
    if number is None:
        if not found:
            raise UnknownAttemptError(f"task {task_id} has no attempt yet")
        return found[-1]
    for attempt in found:
        if attempt.number == number:
            return attempt
    raise UnknownAttemptError(f"task {task_id} has no attempt {number}")


def read_attempt(
    records: Records, inputs: Inputs, run_id: str, task_id: str, number: int | None
) -> OpenedAttempt:
    """What opening the attempt needs of the run: the attempt, its task, and the task's checks,
    with a held-out check reduced to its name."""
    run = records.run(run_id)
    handoff = read_inputs(inputs, run.input_revision)
    if task_id not in {task.id for task in handoff.manifest.tasks}:
        raise UnknownAttemptError(f"the run has no task {task_id}")
    attempt = find_attempt(records, run_id, task_id, number)
    return opened(
        run_id, handoff.manifest, handoff.acceptance, attempt, kept_bundle(records, attempt)
    )


def kept_bundle(records: Records, attempt: AttemptRecord) -> KeptBundle | None:
    """What the attempt's commit was kept as: with the attempt when it was rejected, with its task
    when it was accepted. None when no bundle was kept."""
    if attempt.bundle is not None:
        return attempt.bundle
    commit = attempt.result.candidate_commit if attempt.result else None
    for held in records.tasks(attempt.run_id):
        if (
            held.task_id == attempt.task_id
            and commit is not None
            and held.accepted_commit == commit
        ):
            return held.bundle
    return None


def attempt_bundle(records: Records, run_id: str, task_id: str, number: int | None) -> KeptBundle:
    """`kept_bundle` of the attempt, or a NoBundleError."""
    attempt = find_attempt(records, run_id, task_id, number)
    kept = kept_bundle(records, attempt)
    if kept is None:
        raise NoBundleError(f"no bundle of attempt {attempt.attempt_id} was kept")
    return kept
