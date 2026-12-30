"""The routes of one run whose record, manifest or task record does not load."""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from control_fixture import damage_run_control
from idp_fixture import FakeIdp
from local_api import local_api

from api_server import call, make_app, queue_upload, serve
from bundle_fixture import Bundle
from records_fixture import damage_run, damage_task, make_task, move
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.local import LocalStore
from relay_store.s3 import S3Inputs

BROKEN = '{"run_id": "SECRET-SNIPPET"}'


class Queued:
    def __init__(self, url: str, backend: Backend, run_id: str, content: str) -> None:
        self.url = url
        self.backend = backend
        self.run_id = run_id
        self.content = content

    def damage_manifest(self) -> None:
        inputs = self.backend.inputs
        if isinstance(inputs, S3Inputs):
            key = f"inputs/{self.content}/manifest.json"
            inputs.client.put_object(Bucket=inputs.bucket, Key=key, Body=BROKEN.encode())
            return
        records = self.backend.records
        assert isinstance(records, LocalStore)
        path = records._inputs(self.content) / "manifest.json"
        path.chmod(0o644)
        path.write_text(BROKEN)


@pytest.fixture(params=["file", pytest.param("dynamodb", marks=pytest.mark.docker)])
def queued(
    request: pytest.FixtureRequest, idp: FakeIdp, bundle: Bundle, tmp_path: Path
) -> Iterator[Queued]:
    if request.param == "file":
        with local_api(tmp_path / "store", idp) as (url, backend, store):
            content = bundle.store_in(store)
            made = call(
                url,
                idp,
                "POST",
                "/runs",
                json={"content_sha256": content},
                headers={"Idempotency-Key": "k"},
            )
            assert made.status_code == 201, made.text
            yield Queued(url, backend, made.json()["run"]["run_id"], content)
        return
    cloud: Backend = request.getfixturevalue("cloud")
    with serve(make_app(cloud, idp)) as url:
        run = queue_upload(url, idp, "k", bundle).json()["run"]
        yield Queued(url, cloud, run["run_id"], run["input_revision"])


def detail(queued: Queued, idp: FakeIdp) -> dict[str, Any]:
    response = call(queued.url, idp, "GET", f"/runs/{queued.run_id}")
    assert response.status_code == 200, response.text
    assert "SECRET" not in response.text
    return dict(response.json())


def refused(
    queued: Queued, idp: FakeIdp, method: str, path: str, code: str = "damaged_record", **more: Any
) -> None:
    response = call(queued.url, idp, method, f"/runs/{queued.run_id}{path}", **more)
    assert (response.status_code, response.json()["error"]["code"]) == (409, code), path
    assert "SECRET" not in response.text


def test_a_damaged_record_answers_with_the_run_id_and_nothing_guessed(
    queued: Queued, idp: FakeIdp
) -> None:
    damage_run(queued.backend.records, queued.run_id, BROKEN)
    assert detail(queued, idp) == {
        "run": {"run_id": queued.run_id, "state": "damaged"},
        "unreadable": {"part": "record", "state": None, "cancel": False},
        "tasks": [],
        "candidate": None,
        "pull_request": None,
        "publish_request": None,
        "control": None,
        "control_damaged": False,
        "questions": [],
        "damaged": [],
        "hints": [],
    }


def test_every_other_route_of_a_damaged_record_answers_in_the_error_shape(
    queued: Queued, idp: FakeIdp
) -> None:
    damage_run(queued.backend.records, queued.run_id, BROKEN)
    for path in ("/report", "/events", "/questions", "/carry-basis", "/tasks/api/attempts/1"):
        refused(queued, idp, "GET", path)
    for path in ("/pause", "/resume", "/cancel"):
        refused(queued, idp, "POST", path)
    refused(queued, idp, "POST", "/publish", json={"expected_version": 0})
    refused(queued, idp, "POST", "/tasks/api/hints", json={"text": "try the lemma"})
    assert queued.backend.records.runs_by_id([queued.run_id]) == {}


def test_a_damaged_manifest_keeps_the_record_and_takes_a_cancel(
    queued: Queued, idp: FakeIdp
) -> None:
    queued.damage_manifest()
    body = detail(queued, idp)
    assert body["run"]["state"] == "damaged"
    assert body["run"]["project_id"] == "finite-model-demo"
    assert body["unreadable"] == {"part": "manifest", "state": "queued", "cancel": True}
    refused(queued, idp, "GET", "/report")
    refused(queued, idp, "POST", "/tasks/api/hints", json={"text": "try the lemma"})
    events = call(queued.url, idp, "GET", f"/runs/{queued.run_id}/events")
    assert events.status_code == 200, events.text

    asked = call(queued.url, idp, "POST", f"/runs/{queued.run_id}/cancel")
    assert asked.status_code == 202, asked.text
    control = detail(queued, idp)["control"]
    assert (control["wanted"], control["pending"]) == ("cancelled", True)


def test_a_damaged_task_record_offers_no_cancel_and_the_route_refuses_one(
    queued: Queued, idp: FakeIdp
) -> None:
    damage_task(queued.backend.records, make_task(queued.backend.records, queued.run_id), BROKEN)
    body = detail(queued, idp)
    assert body["run"]["state"] == "damaged"
    assert body["unreadable"] == {"part": "records", "state": "queued", "cancel": False}
    refused(queued, idp, "POST", "/cancel", "damaged_records")


@pytest.mark.parametrize("why", ["ended", "unreadable_request"])
def test_no_cancel_is_offered_where_the_route_would_refuse_it(
    queued: Queued, idp: FakeIdp, why: str
) -> None:
    records = queued.backend.records
    if why == "ended":
        move(records, records.run(queued.run_id), RunState.CANCELLED)
    else:
        asked = call(queued.url, idp, "POST", f"/runs/{queued.run_id}/pause")
        assert asked.status_code == 202, asked.text
        damage_run_control(records, queued.run_id)
    queued.damage_manifest()
    body = detail(queued, idp)
    assert body["unreadable"]["cancel"] is False
    assert body["control_damaged"] is (why == "unreadable_request")


@pytest.mark.parametrize(
    ("part", "error"),
    [
        ("record", "DamagedRecordError"),
        ("manifest", "DamagedManifestError"),
        ("records", "DamagedRecordError"),
    ],
)
def test_a_damaged_detail_logs_the_class_of_the_failure_and_nothing_else(
    queued: Queued, idp: FakeIdp, caplog: pytest.LogCaptureFixture, part: str, error: str
) -> None:
    records = queued.backend.records
    if part == "record":
        damage_run(records, queued.run_id, BROKEN)
    elif part == "manifest":
        queued.damage_manifest()
    else:
        damage_task(records, make_task(records, queued.run_id), BROKEN)
    caplog.set_level(logging.ERROR, logger="relay_api")
    assert detail(queued, idp)["unreadable"]["part"] == part
    logged = [r.getMessage() for r in caplog.records if r.name == "relay_api"]
    assert logged == [f"store failure: {error}"]
