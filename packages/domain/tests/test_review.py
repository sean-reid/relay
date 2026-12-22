import pytest
from pydantic import ValidationError

from relay_domain.review import (
    REVIEW_REJECTED,
    ReviewFinding,
    ReviewVerdict,
    finding_text,
    rejection_detail,
)
from relay_domain.routes import (
    SMALL_CODE,
    STANDARD_CODE,
    STANDARD_MODEL,
    TOP_CODE,
    TOP_MODEL,
    model_of,
    review_policy,
)

FINDING = {"file": "src/report.py", "line": 12, "problem": "The total skips the last row."}


def test_an_approval_has_no_findings_and_a_rejection_has_one() -> None:
    assert ReviewVerdict.model_validate({"verdict": "approve"}).approved
    rejected = ReviewVerdict.model_validate({"verdict": "reject", "findings": [FINDING]})
    assert not rejected.approved
    with pytest.raises(ValidationError, match="names at least one finding"):
        ReviewVerdict.model_validate({"verdict": "reject"})
    with pytest.raises(ValidationError, match="approval has no findings"):
        ReviewVerdict.model_validate({"verdict": "approve", "findings": [FINDING]})


@pytest.mark.parametrize(
    "data",
    [
        {"verdict": "maybe"},
        {"verdict": "approve", "extra": 1},
        {"verdict": "reject", "findings": [{**FINDING, "line": 0}]},
        {"verdict": "reject", "findings": [{**FINDING, "end_line": 3}]},
        {"verdict": "reject", "findings": [{**FINDING, "problem": ""}]},
        {"verdict": "reject", "findings": [{"file": "a.py", "problem": "x"}]},
    ],
)
def test_a_verdict_that_does_not_fit_the_shape_is_refused(data: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ReviewVerdict.model_validate(data)


def test_a_finding_is_one_line_with_its_place_and_a_range_when_it_has_one() -> None:
    assert finding_text(ReviewFinding.model_validate(FINDING)) == (
        "src/report.py:12: The total skips the last row."
    )
    ranged = ReviewFinding.model_validate({**FINDING, "end_line": 15, "problem": "a  b\nc"})
    assert finding_text(ranged) == "src/report.py:12-15: a b c"


def test_a_rejection_tells_the_next_attempt_the_finding_lines() -> None:
    verdict = ReviewVerdict.model_validate({"verdict": "reject", "findings": [FINDING, FINDING]})
    assert rejection_detail(verdict).splitlines() == [
        REVIEW_REJECTED,
        "src/report.py:12: The total skips the last row.",
        "src/report.py:12: The total skips the last row.",
    ]


@pytest.mark.parametrize(
    ("policy", "reviewer"),
    [(SMALL_CODE, STANDARD_CODE), (STANDARD_CODE, TOP_CODE), (TOP_CODE, STANDARD_CODE)],
)
def test_a_review_runs_on_a_model_other_than_the_attempts(policy: str, reviewer: str) -> None:
    assert review_policy(policy) == reviewer
    assert model_of(policy) != model_of(reviewer)


def test_a_review_stays_on_the_attempts_policy_when_no_other_model_is_routed() -> None:
    only = {STANDARD_CODE: __import__("relay_domain.routes", fromlist=["x"]).STANDARD_ROUTE}
    assert review_policy(STANDARD_CODE, only) == STANDARD_CODE
    assert model_of(STANDARD_CODE) == STANDARD_MODEL
    assert model_of(TOP_CODE) == TOP_MODEL
    assert model_of("unknown@1") is None
