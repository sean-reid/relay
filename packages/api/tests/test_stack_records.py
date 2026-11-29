from typing import Any

import pytest
from idp_fixture import FakeIdp

from api_server import call, queue_upload
from bundle_fixture import Bundle
from records_fixture import T0
from relay_domain.stacking import MilestoneRecord, MilestoneState, StackRecord
from relay_store.backend import Backend
from relay_store.summary import refresh

pytestmark = pytest.mark.docker


def test_saving_stack_records_leaves_the_run_list_and_summary_as_they_were(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = str(queue_upload(api, idp, "k", bundle).json()["run"]["run_id"])
    assert refresh(cloud.records, cloud.evidence, run_id) is None

    def snapshot() -> tuple[Any, Any, Any]:
        runs = call(api, idp, "GET", "/runs")
        detail = call(api, idp, "GET", f"/runs/{run_id}")
        assert (runs.status_code, detail.status_code) == (200, 200)
        return runs.json(), detail.json(), cloud.records.summaries([run_id])[run_id]

    before = snapshot()
    cloud.stack.save_milestone(
        MilestoneRecord(
            schema_version="1.0",
            run_id=run_id,
            milestone_id="core",
            state=MilestoneState.BUILT,
            version=0,
            updated_at=T0,
            head="1" * 40,
            base="2" * 40,
            merged_head="3" * 40,
        ),
        None,
    )
    cloud.stack.save_stack(
        StackRecord(
            schema_version="1.0",
            run_id=run_id,
            version=0,
            updated_at=T0,
            integration_branch="relay/integration",
        ),
        None,
    )
    assert len(cloud.stack.milestones(run_id)) == 1
    assert snapshot() == before
