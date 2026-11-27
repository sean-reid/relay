from typing import Any

import pytest
from idp_fixture import SUB, FakeIdp

from api_server import READ_ONLY, access_token, call, queue_upload
from bundle_fixture import Bundle
from records_fixture import move
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.backend import Backend

pytestmark = pytest.mark.docker


def publishing(api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, key: str = "k") -> RunRecord:
    queued = queue_upload(api, idp, key, bundle).json()["run"]
    run = RunRecord.model_validate(queued)
    for target in (RunState.RUNNING, RunState.VERIFYING, RunState.PUBLISHING):
        run = move(cloud.records, run, target)
    return run


def ask(api: str, idp: FakeIdp, run_id: str, version: Any, **options: Any) -> Any:
    return call(
        api, idp, "POST", f"/runs/{run_id}/publish", json={"expected_version": version}, **options
    )


def test_a_publishing_run_takes_a_request_and_detail_shows_it(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = publishing(api, idp, bundle, cloud)
    path = f"/runs/{run.run_id}"
    assert call(api, idp, "GET", path).json()["publish_request"] is None

    response = ask(api, idp, run.run_id, run.version)
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"run", "publish_request"}
    assert RunRecord.model_validate(body["run"]) == run
    request = body["publish_request"]
    assert request["run_id"] == run.run_id
    assert request["requested_by"] == {"kind": "owner", "id": SUB}
    assert (request["run_version"], request["problem"], request["attempted_at"]) == (
        run.version,
        None,
        None,
    )
    assert call(api, idp, "GET", path).json()["publish_request"] == request
    stored = cloud.records.publish_request(run.run_id)
    assert stored is not None
    assert stored.model_dump(mode="json") == request


def test_a_repeat_while_pending_answers_200_with_the_first_request(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = publishing(api, idp, bundle, cloud)
    first = ask(api, idp, run.run_id, run.version)
    again = ask(api, idp, run.run_id, run.version)
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json() == first.json()


def test_a_failed_request_is_replaced_by_a_new_one(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = publishing(api, idp, bundle, cloud)
    first = ask(api, idp, run.run_id, run.version).json()["publish_request"]
    seen = cloud.records.publish_request(run.run_id)
    assert seen is not None
    cloud.records.fail_publish(seen, "The branch is taken.", seen.requested_at)
    shown = call(api, idp, "GET", f"/runs/{run.run_id}").json()["publish_request"]
    assert shown["problem"] == "The branch is taken."

    retried = ask(api, idp, run.run_id, run.version)
    assert retried.status_code == 202
    fresh = retried.json()["publish_request"]
    assert (fresh["problem"], fresh["attempted_at"]) == (None, None)
    assert fresh["requested_at"] > first["requested_at"]


def test_a_version_the_run_moved_past_is_a_409_stale_version(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = publishing(api, idp, bundle, cloud)
    response = ask(api, idp, run.run_id, run.version - 1)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_version"
    assert cloud.records.publish_request(run.run_id) is None


def test_a_run_in_another_state_is_a_409_not_publishing(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    queued = RunRecord.model_validate(queue_upload(api, idp, "queued", bundle).json()["run"])
    response = ask(api, idp, queued.run_id, queued.version)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_publishing"
    assert cloud.records.publish_request(queued.run_id) is None


def test_an_unknown_run_is_a_404(api: str, idp: FakeIdp) -> None:
    response = ask(api, idp, "11111111-2222-4333-8444-555555555555", 1)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_run"
    assert ask(api, idp, "not-a-run", 1).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"expected_version": "3"},
        {"expected_version": -1},
        {"expected_version": True},
        {"expected_version": 1, "extra": 1},
        [],
    ],
)
def test_a_malformed_body_is_a_400(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend, body: Any
) -> None:
    run = publishing(api, idp, bundle, cloud)
    response = call(api, idp, "POST", f"/runs/{run.run_id}/publish", json=body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "malformed_request"
    assert cloud.records.publish_request(run.run_id) is None


def test_a_token_that_can_only_read_cannot_ask(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = publishing(api, idp, bundle, cloud)
    response = ask(api, idp, run.run_id, run.version, token=access_token(idp, READ_ONLY))
    assert response.status_code == 403
    assert cloud.records.publish_request(run.run_id) is None


def test_a_request_made_before_the_run_was_verified_again_is_replaced(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = publishing(api, idp, bundle, cloud)
    first = ask(api, idp, run.run_id, run.version).json()["publish_request"]
    again = run
    for target in (RunState.VERIFYING, RunState.PUBLISHING):
        again = move(cloud.records, again, target)
    second = ask(api, idp, run.run_id, again.version)
    assert second.status_code == 202
    assert second.json()["publish_request"]["run_version"] == again.version
    assert second.json()["publish_request"]["requested_at"] > first["requested_at"]
