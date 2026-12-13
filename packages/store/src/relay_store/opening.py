"""Reading one attempt of a run with what opening it locally needs, and finding its bundle."""

from relay_domain.opening import OpenedAttempt, opened
from relay_domain.tasks import AttemptRecord, KeptBundle
from relay_store.bundles import Bundles
from relay_store.carry import read_inputs
from relay_store.errors import NoBundleError, NoLogError, UnknownAttemptError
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


def attempt_log(
    records: Records,
    inputs: Inputs,
    bundles: Bundles | None,
    run_id: str,
    task_id: str,
    number: int | None,
    check_id: str,
) -> bytes:
    """The log a check of the attempt wrote. A check that holds out files, or shares its
    verification log with one, has none to give."""
    found = read_attempt(records, inputs, run_id, task_id, number)
    if check_id in found.no_logs:
        raise NoLogError(f"no log of check {check_id} is kept or shown")
    if check_id not in {item.check_id for item in found.attempt.checks}:
        raise NoLogError(f"attempt {found.attempt.attempt_id} did not run check {check_id}")
    data = (
        None if bundles is None else bundles.fetch_log(run_id, found.attempt.attempt_id, check_id)
    )
    if data is None:
        raise NoLogError(f"no log of check {check_id} was kept")
    return data
