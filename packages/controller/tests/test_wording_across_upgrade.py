"""An attempt stored before an upgrade and one made after it compare as the same failure."""

from datetime import UTC, datetime

from relay_controller import feedback
from relay_controller.checks import _start_failure
from relay_controller.sentences import scan_timed_out
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.review import ReviewFinding, ReviewVerdict, rejection_detail
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord, CheckRecord

FINDING = ReviewFinding(file="src/api.txt", line=1, problem="The note is wrong.")


def attempt(
    number: int, detail: str = "", check: str = "", category: FailureCategory | None = None
) -> AttemptRecord:
    checks = (
        CheckRecord(
            check_id="unit",
            version=1,
            adapter=CheckAdapter.COMMAND,
            outcome=CheckOutcome.FAILED,
            commit="a" * 40,
            detail=check,
        ),
    )
    return AttemptRecord(
        schema_version="1.0",
        run_id="0" * 8 + "-0000-4000-8000-" + "0" * 12,
        task_id="api",
        attempt_id=f"api-{number}",
        number=number,
        input_revision="b" * 64,
        state=AttemptState.REJECTED,
        version=1,
        holder="local",
        fencing_token=number,
        base_commit="c" * 40,
        checks=checks if check else (),
        failure_category=category or FailureCategory.SEMANTIC,
        detail=detail,
        updated_at=datetime(2026, 12, 1, tzinfo=UTC),
    )


def test_a_check_detail_stored_before_the_upgrade_repeats() -> None:
    stored = [
        "the scan timed out on this candidate (scan timed out after 1 second)",
        "could not start go: it is not on the controller's PATH. "
        "The local runner resolves check programs on the PATH the controller was started with.",
    ]
    built = [
        scan_timed_out("scan timed out after 1 second"),
        _start_failure("go", "", FileNotFoundError()),
    ]
    for before, after in zip(stored, built, strict=True):
        assert feedback.repeats(attempt(1, check=before), attempt(2, check=after))


def test_a_review_stored_before_the_upgrade_repeats() -> None:
    stored = "the review rejected the candidate\nsrc/api.txt:1: The note is wrong."
    built = rejection_detail(ReviewVerdict(verdict="reject", findings=(FINDING,)))
    assert feedback.repeats(
        attempt(1, stored, category=FailureCategory.REVIEW),
        attempt(2, built, category=FailureCategory.REVIEW),
    )
