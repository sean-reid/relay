from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from control_fixture import damage_run_control, damage_store_control, go, stored_text
from idp_fixture import SUB, FakeIdp

from api_server import READ_ONLY, access_token, call, queue_upload
from bundle_fixture import Bundle
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.summary import refresh

pytestmark = pytest.mark.docker

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
UNKNOWN = "0194f5a0-0000-7000-8000-000000000009"
RUN_KEYS = {
    "schema_version",
    "run_id",
    "wanted",
    "requested_by",
    "requested_at",
    "version",
    "pending",
}
STORE_KEYS = {"schema_version", "paused", "changed_by", "changed_at", "spans", "version"}


def make_run(api: str, idp: FakeIdp, bundle: Bundle, key: str = "k") -> str:
    return str(queue_upload(api, idp, key, bundle).json()["run"]["run_id"])


def post(api: str, idp: FakeIdp, path: str, **options: Any) -> Any:
    return call(api, idp, "POST", path, **options)


def error_of(response: Any, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


def test_a_pause_is_stored_with_the_owner_and_pending_until_the_run_is_paused(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    response = post(api, idp, f"/runs/{run_id}/pause")
    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == RUN_KEYS
    assert (body["run_id"], body["wanted"], body["version"], body["pending"]) == (
        run_id,
        "paused",
        0,
        True,
    )
    assert body["requested_by"] == {"kind": "owner", "id": SUB}
    stored = cloud.control.control(run_id)
    assert stored is not None
    assert stored.model_dump(mode="json") == {k: v for k, v in body.items() if k != "pending"}
    assert cloud.records.run(run_id).state is RunState.QUEUED

    go(cloud.records, run_id, RunState.PAUSED)
    again = post(api, idp, f"/runs/{run_id}/pause")
    assert (again.status_code, again.json()["pending"]) == (200, False)


def test_a_repeated_request_answers_200_with_the_same_version(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    run_id = make_run(api, idp, bundle)
    first = post(api, idp, f"/runs/{run_id}/cancel")
    again = post(api, idp, f"/runs/{run_id}/cancel", json={})
    assert (first.status_code, again.status_code) == (202, 200)
    assert again.json() == first.json()
    assert again.json()["version"] == first.json()["version"]


def test_a_resume_after_a_pause_changes_the_control_and_a_cancel_replaces_it(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    assert post(api, idp, f"/runs/{run_id}/pause").status_code == 202
    resumed = post(api, idp, f"/runs/{run_id}/resume")
    assert resumed.status_code == 202
    assert (resumed.json()["wanted"], resumed.json()["pending"]) == ("running", False)
    assert resumed.json()["version"] == 1
    go(cloud.records, run_id, RunState.PAUSED)
    assert call(api, idp, "GET", f"/runs/{run_id}").json()["control"]["pending"] is True
    cancelled = post(api, idp, f"/runs/{run_id}/cancel")
    assert (cancelled.status_code, cancelled.json()["wanted"]) == (202, "cancelled")
    assert cancelled.json()["pending"] is True


def test_each_refusal_is_a_409_with_its_code(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    waiting = make_run(api, idp, bundle, "a")
    error_of(post(api, idp, f"/runs/{waiting}/resume"), 409, "not_paused")

    cancelling = make_run(api, idp, bundle, "b")
    assert post(api, idp, f"/runs/{cancelling}/cancel").status_code == 202
    for verb in ("pause", "resume"):
        error_of(post(api, idp, f"/runs/{cancelling}/{verb}"), 409, "cancelling")

    ended = make_run(api, idp, bundle, "c")
    for state in (RunState.RUNNING, RunState.FAILED):
        go(cloud.records, ended, state)
    for verb in ("pause", "resume", "cancel"):
        error_of(post(api, idp, f"/runs/{ended}/{verb}"), 409, "run_finished")
    assert cloud.control.control(ended) is None


def test_a_store_pause_dated_ahead_makes_a_resume_a_409_clock(
    api: str, idp: FakeIdp, cloud: Backend
) -> None:
    ahead = datetime.now(UTC) + timedelta(days=30)
    cloud.control.set_store(True, OWNER, ahead)
    error_of(post(api, idp, "/control/resume"), 409, "clock")
    assert cloud.control.store_control().paused


def test_an_unknown_or_malformed_run_is_a_404_on_every_route(api: str, idp: FakeIdp) -> None:
    for run_id in (UNKNOWN, "not-a-run", UNKNOWN.upper()):
        for verb in ("pause", "resume", "cancel"):
            error_of(post(api, idp, f"/runs/{run_id}/{verb}"), 404, "unknown_run")


def test_a_read_only_token_gets_403_on_every_post_and_nothing_is_stored(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    token = access_token(idp, READ_ONLY)
    paths = [f"/runs/{run_id}/{verb}" for verb in ("pause", "resume", "cancel")]
    paths += ["/control/pause", "/control/resume"]
    for path in paths:
        assert post(api, idp, path, token=token).status_code == 403, path
    assert cloud.control.control(run_id) is None
    assert cloud.control.store_control().version == 0
    assert call(api, idp, "GET", "/control", token=token).status_code == 200
    assert call(api, idp, "GET", f"/runs/{run_id}", token=token).status_code == 200


def test_run_detail_has_a_null_control_until_one_is_written(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    run_id = make_run(api, idp, bundle)
    path = f"/runs/{run_id}"
    assert call(api, idp, "GET", path).json()["control"] is None
    asked = post(api, idp, f"{path}/pause").json()
    assert call(api, idp, "GET", path).json()["control"] == asked


def test_the_store_switch_reads_unpaused_then_pauses_and_resumes(
    api: str, idp: FakeIdp, cloud: Backend
) -> None:
    before = call(api, idp, "GET", "/control")
    assert before.status_code == 200
    assert set(before.json()) == STORE_KEYS
    assert (before.json()["paused"], before.json()["version"], before.json()["spans"]) == (
        False,
        0,
        [],
    )
    assert cloud.control.store_control().version == 0

    paused = post(api, idp, "/control/pause")
    assert paused.status_code == 202, paused.text
    body = paused.json()
    assert set(body) == STORE_KEYS
    assert (body["paused"], body["version"], len(body["spans"])) == (True, 1, 1)
    assert body["changed_by"] == {"kind": "owner", "id": SUB}
    assert body["spans"][0][1] is None
    assert call(api, idp, "GET", "/control").json() == body

    again = post(api, idp, "/control/pause")
    assert (again.status_code, again.json()) == (200, body)

    resumed = post(api, idp, "/control/resume")
    assert resumed.status_code == 202
    assert (resumed.json()["paused"], resumed.json()["version"]) == (False, 2)
    assert resumed.json()["spans"][0][1] is not None
    assert post(api, idp, "/control/resume").status_code == 200


def test_a_damaged_run_control_is_a_409_and_the_file_is_left_alone(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    assert post(api, idp, f"/runs/{run_id}/pause").status_code == 202
    damage_run_control(cloud.records, run_id, "{not json secret")
    stored = stored_text(cloud.records, run_id)
    for verb in ("pause", "resume", "cancel"):
        refused = post(api, idp, f"/runs/{run_id}/{verb}")
        error_of(refused, 409, "damaged_control")
        assert "secret" not in refused.text
    error_of(call(api, idp, "GET", f"/runs/{run_id}"), 409, "damaged_control")
    assert stored_text(cloud.records, run_id) == stored


def test_a_damaged_store_control_is_a_409_and_the_file_is_left_alone(
    api: str, idp: FakeIdp, cloud: Backend
) -> None:
    assert post(api, idp, "/control/pause").status_code == 202
    damage_store_control(cloud.records)
    stored = stored_text(cloud.records, None)
    error_of(call(api, idp, "GET", "/control"), 409, "damaged_control")
    for verb in ("pause", "resume"):
        error_of(post(api, idp, f"/control/{verb}"), 409, "damaged_control")
    assert stored_text(cloud.records, None) == stored


def test_writing_controls_changes_nothing_else_about_the_run(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    assert refresh(cloud.records, cloud.evidence, run_id) is None

    def snapshot() -> tuple[Any, Any, Any, Any]:
        runs = call(api, idp, "GET", "/runs")
        detail = call(api, idp, "GET", f"/runs/{run_id}")
        events = call(api, idp, "GET", f"/runs/{run_id}/events")
        assert (runs.status_code, detail.status_code, events.status_code) == (200, 200, 200)
        rest = {key: value for key, value in detail.json().items() if key != "control"}
        return runs.json(), rest, events.json(), cloud.records.summaries([run_id])[run_id]

    before = snapshot()
    assert post(api, idp, f"/runs/{run_id}/pause").status_code == 202
    assert post(api, idp, f"/runs/{run_id}/cancel").status_code == 202
    assert post(api, idp, "/control/pause").status_code == 202
    assert snapshot() == before
