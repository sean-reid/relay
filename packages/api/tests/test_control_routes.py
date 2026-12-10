from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from control_fixture import damage_run_control, damage_store_control, go, stored_text
from idp_fixture import SUB, FakeIdp

from api_server import READ_ONLY, access_token, call, make_app, queue_upload, serve
from bundle_fixture import Bundle
from records_fixture import damage_task, make_task
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.errors import StoreUnavailableError
from relay_store.records import Records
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
    shown = call(api, idp, "GET", path).json()
    assert (shown["control"], shown["control_damaged"]) == (None, False)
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
    assert stored_text(cloud.records, run_id) == stored
    shown = call(api, idp, "GET", f"/runs/{run_id}")
    assert shown.status_code == 200, shown.text
    body = shown.json()
    assert (body["control"], body["control_damaged"], body["damaged"]) == (None, True, [])
    assert body["run"]["run_id"] == run_id
    assert "secret" not in shown.text


def test_a_cancel_is_a_409_while_a_task_record_cannot_be_read_and_nothing_is_recorded(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    damage_task(cloud.records, make_task(cloud.records, run_id), "{not json secret")
    refused = post(api, idp, f"/runs/{run_id}/cancel")
    error_of(refused, 409, "damaged_records")
    assert "secret" not in refused.text
    assert cloud.control.control(run_id) is None
    assert post(api, idp, f"/runs/{run_id}/pause").status_code == 202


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


def test_a_repeated_cancel_on_a_run_that_ended_cancelled_answers_200(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    first = post(api, idp, f"/runs/{run_id}/cancel")
    assert first.status_code == 202
    go(cloud.records, run_id, RunState.CANCELLED)
    again = post(api, idp, f"/runs/{run_id}/cancel")
    assert (again.status_code, again.json()["version"]) == (200, first.json()["version"])
    assert again.json()["pending"] is False


def test_a_body_and_a_query_naming_a_time_a_state_and_an_actor_are_ignored(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    forged = {
        "at": "2001-01-01T00:00:00Z",
        "wanted": "cancelled",
        "requested_by": {"kind": "controller", "id": "someone"},
        "actor": "someone",
        "paused": False,
    }
    for verb, wanted in (("pause", "paused"), ("cancel", "cancelled")):
        run_id = make_run(api, idp, bundle, verb)
        sent = post(api, idp, f"/runs/{run_id}/{verb}", json=forged, params=forged)
        assert sent.status_code == 202, sent.text
        body = sent.json()
        assert (body["wanted"], body["requested_by"]) == (wanted, {"kind": "owner", "id": SUB})
        assert body["requested_at"].startswith(str(datetime.now(UTC).year))
    resume_id = make_run(api, idp, bundle, "resume")
    assert post(api, idp, f"/runs/{resume_id}/pause").status_code == 202
    sent = post(api, idp, f"/runs/{resume_id}/resume", json=forged, params=forged)
    assert (sent.status_code, sent.json()["wanted"]) == (202, "running")

    held = post(api, idp, "/control/pause", json=forged, params=forged)
    assert held.status_code == 202
    assert held.json()["paused"] is True
    assert held.json()["changed_by"] == {"kind": "owner", "id": SUB}
    assert held.json()["spans"][0][0] != forged["at"]
    freed = post(api, idp, "/control/resume", json=forged, params=forged)
    assert (freed.status_code, freed.json()["paused"]) == (202, False)


class OneRead:
    """Records whose second `run` read fails, as a throttled store would."""

    def __init__(self, inner: Records) -> None:
        self.inner = inner
        self.reads = 0

    def run(self, run_id: str) -> Any:
        self.reads += 1
        if self.reads > 1:
            raise StoreUnavailableError("throttled")
        return self.inner.run(run_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


def test_a_request_reads_the_run_once_so_a_failed_second_read_cannot_fail_the_write(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = make_run(api, idp, bundle)
    flaky = OneRead(cloud.records)
    with serve(make_app(replace(cloud, records=cast(Records, flaky)), idp)) as url:
        sent = call(url, idp, "POST", f"/runs/{run_id}/pause")
    assert sent.status_code == 202, sent.text
    assert (sent.json()["wanted"], sent.json()["pending"]) == ("paused", True)
    assert flaky.reads == 1
    stored = cloud.control.control(run_id)
    assert stored is not None
    assert stored.version == 0
