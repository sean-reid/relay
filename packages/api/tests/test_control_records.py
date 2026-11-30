from typing import Any

import pytest
from idp_fixture import FakeIdp

from api_server import call, queue_upload
from bundle_fixture import Bundle
from records_fixture import T0
from relay_domain.control import Wanted
from relay_domain.events import Actor, ActorKind
from relay_store.backend import Backend
from relay_store.summary import refresh

pytestmark = pytest.mark.docker

OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def test_saving_controls_leaves_the_run_list_detail_and_summary_as_they_were(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = str(queue_upload(api, idp, "k", bundle).json()["run"]["run_id"])
    assert refresh(cloud.records, cloud.evidence, run_id) is None

    def snapshot() -> tuple[Any, Any, Any]:
        runs = call(api, idp, "GET", "/runs")
        detail = call(api, idp, "GET", f"/runs/{run_id}")
        assert (runs.status_code, detail.status_code) == (200, 200)
        rest = {key: value for key, value in detail.json().items() if key != "control"}
        return runs.json(), rest, cloud.records.summaries([run_id])[run_id]

    before = snapshot()
    asked = cloud.control.request(run_id, Wanted.PAUSED, OWNER, T0)
    cloud.control.request(run_id, Wanted.CANCELLED, OWNER, T0)
    cloud.control.set_store(True, OWNER, T0)
    assert cloud.control.control(run_id) is not None
    assert asked.changed
    assert cloud.control.store_control().paused
    assert snapshot() == before
