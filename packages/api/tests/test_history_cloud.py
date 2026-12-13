"""GET /history/spend over DynamoDB and S3."""

from decimal import Decimal

import pytest
from idp_fixture import FakeIdp
from spend_fixture import queued
from spend_history_fixture import finish

from api_server import call
from bundle_fixture import Bundle
from relay_domain.estimate import SpentHistory
from relay_domain.states import TaskState
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def test_finished_tasks_of_queued_runs_come_back_with_their_summed_spend(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    first, second = (queued(api, idp, bundle, f"k{number}") for number in range(2))
    finish(cloud, first, "rust-implementation", ["0.10", "0.15"])
    finish(cloud, second, "rust-implementation", ["9.00"], TaskState.CANCELLED)
    found = call(api, idp, "GET", "/history/spend")
    assert found.status_code == 200, found.text
    history = SpentHistory.model_validate(found.json())
    assert history.runs_read == 2
    assert [(row.run_id, row.spent_usd) for row in history.items] == [(first, Decimal("0.25"))]
