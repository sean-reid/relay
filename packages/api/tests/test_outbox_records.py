from typing import Any

import pytest
from idp_fixture import FakeIdp

from api_server import call, queue_upload
from bundle_fixture import Bundle
from records_fixture import T0
from relay_domain.outbox import Failed, Sent
from relay_store.backend import Backend
from relay_store.summary import refresh

pytestmark = pytest.mark.docker


def test_recording_deliveries_leaves_the_run_list_detail_and_summary_as_they_were(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = str(queue_upload(api, idp, "k", bundle).json()["run"]["run_id"])
    assert refresh(cloud.records, cloud.evidence, run_id) is None

    def snapshot() -> tuple[Any, Any, Any, Any]:
        runs = call(api, idp, "GET", "/runs")
        detail = call(api, idp, "GET", f"/runs/{run_id}")
        questions = call(api, idp, "GET", "/questions")
        assert (runs.status_code, detail.status_code, questions.status_code) == (200, 200, 200)
        return runs.json(), detail.json(), questions.json(), cloud.records.summaries([run_id])

    before = snapshot()
    failed, asked = f"run/{run_id}/failed", f"question/{run_id}/task-1"
    cloud.outbox.set_cutover(T0)
    cloud.outbox.record(failed, "run_failed", Failed("ChannelError"), T0)
    cloud.outbox.record(asked, "question", Sent(), T0)
    assert set(cloud.outbox.known([failed, asked])) == {failed, asked}
    assert cloud.outbox.cutover() == T0
    assert snapshot() == before
