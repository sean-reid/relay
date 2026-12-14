"""GET /runs beside the summaries a controller wrote to DynamoDB, with spend from evidence in S3."""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import EndpointConnectionError
from idp_fixture import FakeIdp
from slice_support import Clock, init_repo, metered, submit_slice_to

from api_server import call, queue_upload
from bundle_fixture import Bundle
from relay_controller.local import carry
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.dynamo import DynamoRecords
from repo_fixture import isolated_git

pytestmark = pytest.mark.docker


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture
def clock() -> Clock:
    ticks = iter(range(100_000))
    start = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
    return lambda: start + timedelta(seconds=next(ticks))


def listed(api: str, idp: FakeIdp, **params: Any) -> dict[str, dict[str, Any]]:
    page = call(api, idp, "GET", "/runs", params=params)
    assert page.status_code == 200, page.text
    return {item["run"]["run_id"]: item for item in page.json()["items"]}


def test_the_list_shows_the_summary_the_controller_wrote(
    api: str, idp: FakeIdp, cloud: Backend, tmp_path: Path, clock: Callable[[], datetime]
) -> None:
    repo = init_repo(tmp_path / "project")
    carried = submit_slice_to(repo, cloud.records, cloud.inputs)
    run = carry(
        cloud.records,
        cloud.inputs,
        cloud.scratch,
        carried,
        metered(cloud.evidence),
        clock,
        evidence=cloud.evidence,
    )
    assert run.state is RunState.PUBLISHING
    waiting = submit_slice_to(
        repo, cloud.records, cloud.inputs, lambda run: run.update(project_id="other")
    )

    items = listed(api, idp)
    assert set(items) == {carried, waiting}
    written = cloud.records.summaries([carried])[carried]
    assert items[carried]["summary"] == written.model_dump(mode="json")
    assert items[carried]["run"]["state"] == "publishing"
    assert items[waiting]["summary"] is None

    summary = items[carried]["summary"]
    assert summary["tasks"]["accepted"] == 3
    assert sum(summary["tasks"].values()) == 3
    assert summary["attempts"] == 3
    assert "publish" in summary["blocker"]
    report = call(api, idp, "GET", f"/runs/{carried}/report").json()
    costs = [
        Decimal(attempt["evidence"]["ledger_usd"])
        for task in report["tasks"]
        for attempt in task["attempts"]
    ]
    assert Decimal(summary["settled_usd"]) == sum(costs, Decimal(0)) == Decimal("0.0375")

    only = listed(api, idp, state="queued")
    assert set(only) == {waiting}
    detail = call(api, idp, "GET", f"/runs/{carried}").json()
    assert set(detail) == {
        "run",
        "tasks",
        "candidate",
        "pull_request",
        "publish_request",
        "control",
        "control_damaged",
        "questions",
        "damaged",
        "hints",
    }


def test_a_summary_read_that_cannot_reach_the_table_answers_503_and_names_nothing(
    api: str, idp: FakeIdp, cloud: Backend, bundle: Bundle, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert isinstance(cloud.records, DynamoRecords)
    assert queue_upload(api, idp, "k0", bundle).status_code == 201

    def unreachable(**request: Any) -> Any:
        raise EndpointConnectionError(endpoint_url="http://relay-secret-host:1")

    monkeypatch.setattr(cloud.records.client, "batch_get_item", unreachable)
    page = call(api, idp, "GET", "/runs")
    assert page.status_code == 503, page.text
    assert page.json()["error"]["code"] == "store_unavailable"
    assert "Retry-After" in page.headers
    assert "secret" not in page.text
