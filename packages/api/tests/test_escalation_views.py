"""Run detail and the report carry the escalation pool and each task's spend per rung, for a run whose manifest has the block."""

import pytest
import yaml
from idp_fixture import FakeIdp
from spend_fixture import attempted, evidence, keep, queued

from api_server import call
from bundle_fixture import Bundle
from records_fixture import T0
from relay_domain.loading import load_yaml
from relay_domain.states import AttemptState, TaskState
from relay_domain.tasks import TaskRecord
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

TASK = "rust-implementation"


def with_pool(bundle: Bundle) -> None:
    run = load_yaml(bundle.files["run.yaml"].decode())
    run["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "4.00"}
    run["budget"]["escalation_model_usd"] = "8.00"
    bundle.files["run.yaml"] = yaml.safe_dump(run, sort_keys=False).encode()


def escalated(api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend) -> str:
    with_pool(bundle)
    run_id = queued(api, idp, bundle, "pooled")
    cloud.records.create(
        TaskRecord(
            schema_version="1.0",
            run_id=run_id,
            task_id=TASK,
            input_revision=cloud.records.run(run_id).input_revision,
            state=TaskState.ACCEPTED,
            version=0,
            rung=1,
            updated_at=T0,
        )
    )
    attempted(cloud, run_id, 1, AttemptState.REJECTED, route_policy="standard-code@1")
    attempted(cloud, run_id, 2, AttemptState.REJECTED, minutes=10, route_policy="standard-code@1")
    attempted(
        cloud, run_id, 3, AttemptState.ACCEPTED, minutes=20, route_policy="top-code@1", rung=1
    )
    keep(cloud, evidence(run_id, TASK, 1, settled="0.50"))
    keep(cloud, evidence(run_id, TASK, 2, settled="0.25"))
    keep(cloud, evidence(run_id, TASK, 3, settled="1.75"))
    return run_id


def test_run_detail_gives_the_pool_and_each_tasks_spend(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = escalated(api, idp, bundle, cloud)
    detail = call(api, idp, "GET", f"/runs/{run_id}").json()
    assert detail["escalation"] == {
        "to": "top-code@1",
        "task_budget_usd": "4.00",
        "max_attempts": 2,
        "pool_usd": "8.00",
        "committed_usd": "1.75",
        "free_usd": "6.25",
        "over_committed": False,
        "can_escalate": True,
    }
    (task,) = [item for item in detail["tasks"] if item["id"] == TASK]
    assert task["escalation"] == {
        "rung": 1,
        "escalated": True,
        "escalated_on_attempt": 3,
        "rung_0_usd": "0.75",
        "rung_1_usd": "1.75",
    }
    assert detail["run"]["budget_total_usd"] == "28.00"


def test_the_report_and_run_detail_agree(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = escalated(api, idp, bundle, cloud)
    report = call(api, idp, "GET", f"/runs/{run_id}/report").json()
    detail = call(api, idp, "GET", f"/runs/{run_id}").json()
    assert report["escalation"] == detail["escalation"]
    assert [t["escalation"] for t in report["tasks"]] == [t["escalation"] for t in detail["tasks"]]
    text = call(api, idp, "GET", f"/runs/{run_id}/report", headers={"Accept": "text/markdown"}).text
    assert (
        "- Escalation pool $8.00: $1.75 committed, $6.25 free. Another escalation needs $4.00."
        in text
    )


def test_a_run_without_the_block_has_none_of_it(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "plain")
    detail = call(api, idp, "GET", f"/runs/{run_id}").json()
    assert "escalation" not in detail
    assert all("escalation" not in task for task in detail["tasks"])
