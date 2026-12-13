"""GET /runs/{id}/carry-basis over DynamoDB and S3."""

from decimal import Decimal

import pytest
from idp_fixture import FakeIdp
from spend_fixture import queued
from spend_history_fixture import finish

from api_server import call
from bundle_fixture import Bundle
from relay_domain.carry import EarlierRun
from relay_store.backend import Backend
from relay_store.carry import read_earlier

pytestmark = pytest.mark.docker


def test_the_route_returns_what_the_stores_hold_of_the_run(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "k")
    finish(cloud, run_id, "rust-implementation", ["0.10", "0.15"])
    found = call(api, idp, "GET", f"/runs/{run_id}/carry-basis")
    assert found.status_code == 200, found.text
    earlier = EarlierRun.model_validate(found.json())
    assert earlier == read_earlier(cloud.records, cloud.inputs, cloud.evidence, run_id)
    assert earlier.spent_usd == {"rust-implementation": Decimal("0.25")}
    assert [task.task_id for task in earlier.tasks] == ["rust-implementation"]
    assert call(api, idp, "GET", "/runs/not-a-run/carry-basis").status_code == 404
