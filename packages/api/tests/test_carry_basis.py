"""GET /runs/{id}/carry-basis over the file store, through the real app and its guard."""

from decimal import Decimal
from pathlib import Path

import pytest
from idp_fixture import FakeIdp
from local_api import local_api
from spend_history_fixture import finish

from api_server import call, queue
from bundle_fixture import Bundle
from relay_domain.carry import EarlierRun
from relay_domain.states import TaskState
from relay_store.budget import request_budget
from relay_store.carry import read_earlier
from relay_store.errors import StoreUnavailableError


def test_the_route_returns_the_run_its_task_records_and_what_they_settled_on(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    with local_api(tmp_path / "store", idp) as (api, backend, store):
        run_id = str(
            queue(api, idp, "k", content_sha256=bundle.store_in(store)).json()["run"]["run_id"]
        )
        finish(backend, run_id, "rust-implementation", ["0.10", "0.15"])
        found = call(api, idp, "GET", f"/runs/{run_id}/carry-basis")
        expected = read_earlier(backend.records, backend.inputs, backend.evidence, run_id)
    assert found.status_code == 200, found.text
    earlier = EarlierRun.model_validate(found.json())
    assert earlier == expected
    assert earlier.run_id == run_id
    (record,) = earlier.tasks
    assert (record.task_id, record.state) == ("rust-implementation", TaskState.ACCEPTED)
    assert earlier.spent_usd == {"rust-implementation": Decimal("0.25")}
    assert {task.id for task in earlier.manifest.tasks} >= {"rust-implementation"}
    assert any(item.path == "run.yaml" for item in earlier.files)


def test_the_route_needs_a_login_and_a_run_that_exists(tmp_path: Path, idp: FakeIdp) -> None:
    with local_api(tmp_path / "store", idp) as (api, _, _):
        path = "/runs/00000000-aaaa-4bbb-8ccc-eeeeeeeeeeee/carry-basis"
        assert call(api, idp, "GET", path, token="not-a-token").status_code == 401
        assert call(api, idp, "GET", path).status_code == 404
        assert call(api, idp, "GET", "/runs/not-a-run/carry-basis").status_code == 404


def test_reading_stops_when_the_request_has_no_time_left(
    tmp_path: Path, idp: FakeIdp, bundle: Bundle
) -> None:
    with local_api(tmp_path / "store", idp) as (api, backend, store):
        run_id = str(
            queue(api, idp, "k", content_sha256=bundle.store_in(store)).json()["run"]["run_id"]
        )
        finish(backend, run_id, "rust-implementation", ["0.10"])
        with request_budget(-1), pytest.raises(StoreUnavailableError):
            read_earlier(backend.records, backend.inputs, backend.evidence, run_id)
