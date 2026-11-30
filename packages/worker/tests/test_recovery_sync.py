"""A recovered record reaches the bucket in place of the provisional object, on RustFS."""

from journal_support import MONTH, leave_killed, sent, settled

from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence
from relay_store.evidence_s3 import S3Evidence
from relay_store.local import LocalStore
from relay_worker.evidence_sync import upload_missing
from relay_worker.recovery import RECOVERED_DETAIL, recover_attempts
from relay_worker.run import _one_invocation
from relay_worker.spend import prior_spend

RUN = "run-0001"


def test_a_recovered_file_replaces_the_provisional_object_and_is_what_spend_counts(
    store: LocalStore, evidence_s3: S3Evidence
) -> None:
    path = leave_killed(
        store.scratch, RUN, 1, (sent("q1", 500), settled("q1", 120), sent("q2", 700))
    )
    evidence_s3.write(RUN, "api", "api-1", path.read_bytes())
    local = FileEvidence(store.scratch)

    with _one_invocation(store.scratch) as held:
        recover_attempts(store.scratch, lambda message: None, held)
    behind = upload_missing(local, evidence_s3)

    assert (behind.unusable, behind.unsent) == ([], [])
    stored = evidence_s3.read_one(RUN, "api", "api-1")
    assert stored is not None
    assert stored.body == path.read_bytes()
    assert RECOVERED_DETAIL.encode() in stored.body
    assert PROVISIONAL_DETAIL.encode() not in stored.body
    spend = prior_spend(evidence_s3, RUN, ["api"], MONTH, lambda message: None, behind=behind)
    assert (spend.month_nanos, spend.run_nanos, spend.task_nanos["api"]) == (820, 820, 820)

    assert upload_missing(local, evidence_s3) == ([], [])
    assert evidence_s3.read_one(RUN, "api", "api-1") == stored


def test_a_provisional_file_that_stays_provisional_keeps_its_upper_bound_in_the_bucket(
    store: LocalStore, evidence_s3: S3Evidence
) -> None:
    path = leave_killed(store.scratch, RUN, 1, (sent("q1", 500),), journal=False)
    evidence_s3.write(RUN, "api", "api-1", path.read_bytes())
    with _one_invocation(store.scratch) as held:
        recover_attempts(store.scratch, lambda message: None, held)
    behind = upload_missing(FileEvidence(store.scratch), evidence_s3)
    spend = prior_spend(evidence_s3, RUN, ["api"], MONTH, lambda message: None, behind=behind)
    assert spend.task_nanos["api"] == 10**9
