from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from relay_domain.events import Actor, ActorKind
from relay_domain.publishing import PublishRequest

AT = datetime(2026, 11, 27, 9, 0, tzinfo=UTC)
FIELDS = {
    "schema_version": "1.0",
    "run_id": "0194f5a0-0000-7000-8000-000000000001",
    "requested_by": Actor(kind=ActorKind.OWNER, id="owner"),
    "requested_at": AT,
    "run_version": 7,
}


def test_a_new_request_is_pending() -> None:
    request = PublishRequest.model_validate(FIELDS)
    assert request.pending
    assert (request.problem, request.attempted_at) == (None, None)


def test_a_failed_attempt_carries_its_problem_and_its_time() -> None:
    failed = PublishRequest.model_validate(
        {**FIELDS, "problem": "The branch is taken.", "attempted_at": AT}
    )
    assert not failed.pending


@pytest.mark.parametrize(
    "extra",
    [
        {"problem": "The branch is taken."},
        {"attempted_at": AT},
        {"problem": "", "attempted_at": AT},
    ],
)
def test_a_problem_and_its_time_go_together(extra: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        PublishRequest.model_validate({**FIELDS, **extra})


def test_times_are_utc() -> None:
    with pytest.raises(ValidationError):
        PublishRequest.model_validate({**FIELDS, "requested_at": datetime(2026, 11, 27, 9, 0)})
