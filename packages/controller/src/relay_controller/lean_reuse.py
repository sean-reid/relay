"""When the combined check may take a Lean group's pass from the attempt that was accepted.

A group is reused only if every one of its checks has a PASSED record, from one attempt of the
same run that was accepted and whose candidate the run branch integrated, and each of those
records holds the digest the group would have now and the fingerprint its check has now. An
absent digest or fingerprint matches nothing.

A task carried from an earlier run stands in for such an attempt: its commit is the one the run
branch integrated, and the records are the ones its attempt was accepted with.
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from relay_controller.check_result import Executed
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.states import AttemptState
from relay_domain.tasks import REUSED_FROM, AttemptRecord, CandidateRecord, CarriedFrom, CheckRecord


@dataclass(frozen=True)
class Earlier:
    """The checks of the accepted attempt of one task, by check id."""

    attempt_id: str
    checks: Mapping[str, CheckRecord]


def earlier_passes(
    attempts: Callable[[str], Sequence[AttemptRecord]],
    candidate: CandidateRecord,
    run_id: str,
    revision: str,
    carried: Mapping[str, CarriedFrom] | None = None,
) -> dict[str, Earlier]:
    """The accepted attempt of each task the run branch integrated once, with its checks as they
    ran on the candidate commit that was merged."""
    integrated = Counter(step.task_id for step in candidate.integrated)
    found: dict[str, Earlier] = {}
    for step in candidate.integrated:
        if integrated[step.task_id] != 1:
            continue
        origin = (carried or {}).get(step.task_id)
        if origin is not None:
            records = [item for item in origin.checks if item.commit == step.candidate_commit]
            ids = [item.check_id for item in records]
            if step.candidate_commit == origin.commit and len(set(ids)) == len(ids):
                found[step.task_id] = Earlier(
                    f"{origin.attempt_id} of run {origin.run_id}", {i.check_id: i for i in records}
                )
            continue
        for attempt in attempts(step.task_id):
            ours = (
                attempt.attempt_id == step.attempt_id
                and attempt.task_id == step.task_id
                and attempt.run_id == run_id
                and attempt.input_revision == revision
                and attempt.state is AttemptState.ACCEPTED
            )
            records = [item for item in attempt.checks if item.commit == step.candidate_commit]
            ids = [item.check_id for item in records]
            if ours and len(set(ids)) == len(ids):
                found[step.task_id] = Earlier(attempt.attempt_id, {i.check_id: i for i in records})
    return found


class Reuse:
    """The earlier passes a combined check may stand on, and the task that owns each check."""

    def __init__(
        self,
        earlier: Mapping[str, Earlier],
        owners: Mapping[str, str],
        fingerprints: Mapping[str, str],
    ) -> None:
        self._earlier = earlier
        self._owners = owners
        self._fingerprints = fingerprints

    def for_group(
        self, group: Sequence[CheckDefinition]
    ) -> Callable[[str | None], dict[str, Executed] | None]:
        """The question to ask once the digest of `group` is known: its results if they stand,
        else None."""
        earlier = self._earlier.get(self._owners.get(group[0].id, ""))

        def standing(digest: str | None) -> dict[str, Executed] | None:
            if digest is None or earlier is None:
                return None
            found: dict[str, Executed] = {}
            for item in group:
                record = earlier.checks.get(item.id)
                if (
                    record is None
                    or record.outcome is not CheckOutcome.PASSED
                    or record.input_digest != digest
                    or record.fingerprint is None
                    or record.fingerprint != self._fingerprints.get(item.id)
                ):
                    return None
                note = f"{REUSED_FROM} {earlier.attempt_id}: every input is unchanged"
                found[item.id] = Executed(
                    CheckOutcome.PASSED, record.exit_status, note, digest=digest, reused=True
                )
            return found

        return standing


def stamped(
    fingerprints: Mapping[str, str],
    checks: Sequence[CheckRecord],
    digests: Mapping[str, str] | None = None,
) -> tuple[CheckRecord, ...]:
    """`checks`, each with the fingerprint its check has in the bundle and, when `digests` is
    given, the install digest of its environment."""
    return tuple(
        item.model_copy(
            update={
                "fingerprint": fingerprints.get(item.check_id),
                "dependency_digest": (digests or {}).get(item.check_id, item.dependency_digest),
            }
        )
        for item in checks
    )
