import json
from datetime import UTC, datetime
from typing import Any

import httpx2
import pytest
from idp_fixture import SUB, FakeIdp

from api_server import call, queue, queue_upload, upload
from bundle_fixture import Bundle
from records_fixture import make_attempt, make_task
from relay_domain.events import Actor, ActorKind
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.backend import Backend
from relay_store.records import resolve

pytestmark = pytest.mark.docker


def test_health_reports_the_version(api: str, idp: FakeIdp) -> None:
    response = call(api, idp, "GET", "/health")
    assert response.status_code == 200
    assert response.json() == {"version": "test"}


def test_a_bundle_is_uploaded_with_presigned_puts_and_queued(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    upload_id = upload(api, idp, bundle)
    response = queue(
        api, idp, "first", upload_id=upload_id, content_sha256=bundle.index().content_sha256
    )
    assert response.status_code == 201
    created = response.json()
    assert created["created"] is True
    run = RunRecord.model_validate(created["run"])
    assert cloud.records.run(run.run_id) == run
    assert run.input_revision == bundle.index().content_sha256
    first = cloud.records.events(run.run_id)[0]
    assert (first.actor.kind.value, first.actor.id) == ("owner", SUB)
    assert cloud.inputs.index(run.input_revision) == bundle.index()
    assert call(api, idp, "DELETE", f"/uploads/{upload_id}").status_code == 204


def test_the_same_key_and_content_answers_200_with_the_first_run(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    first = queue_upload(api, idp, "again", bundle).json()
    again = queue_upload(api, idp, "again", bundle)
    assert again.status_code == 200
    assert again.json() == {"run": first["run"], "created": False}
    kept = queue(api, idp, "another", content_sha256=bundle.index().content_sha256)
    assert kept.status_code == 201
    assert kept.json()["run"]["run_id"] != first["run"]["run_id"]


def test_the_same_key_with_other_content_is_a_conflict(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    assert queue_upload(api, idp, "clash", bundle).status_code == 201
    other = Bundle()
    other.files["brief.md"] = b"# Goal\n\nSomething else.\n"
    response = queue_upload(api, idp, "clash", other)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "idempotency_conflict"


def test_lookup_finds_a_queued_run_and_404s_otherwise(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    sha = bundle.index().content_sha256
    query = {"key": "looked-up", "content_sha256": sha}
    missing = call(api, idp, "GET", "/runs/lookup", params=query)
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "unknown_run")
    run = queue_upload(api, idp, "looked-up", bundle).json()["run"]
    found = call(api, idp, "GET", "/runs/lookup", params=query)
    assert (found.status_code, found.json()) == (200, {"run": run})


def test_runs_page_newest_first_with_an_opaque_cursor(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    sha = bundle.index().content_sha256
    queue_upload(api, idp, "k0", bundle)
    ids = [queue(api, idp, f"k{n}", content_sha256=sha).json()["run"]["run_id"] for n in (1, 2)]
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 2, **({"before": cursor} if cursor else {})}
        page = call(api, idp, "GET", "/runs", params=params).json()
        assert len(page["items"]) <= 2
        seen += [item["run"]["run_id"] for item in page["items"]]
        cursor = page["next"]
        if cursor is None:
            break
    assert len(seen) == 3
    assert seen[:2] == ids[::-1]
    queued = call(api, idp, "GET", "/runs", params={"state": ["queued", "running"]}).json()
    assert len(queued["items"]) == 3
    none = call(api, idp, "GET", "/runs", params={"state": "cancelled"}).json()
    assert none == {"items": [], "next": None}


def test_a_run_reads_as_detail_events_and_both_report_forms(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = queue_upload(api, idp, "readable", bundle).json()["run"]
    path = f"/runs/{run['run_id']}"
    detail = call(api, idp, "GET", path).json()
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
    assert detail["run"] == run
    assert detail["tasks"]
    assert detail["candidate"] is None

    assert all("evidence" in attempt for task in detail["tasks"] for attempt in task["attempts"])
    events = call(api, idp, "GET", path + "/events", params={"limit": 1}).json()
    assert [item["new_state"] for item in events["items"]] == ["queued"]
    assert events["next"] == "1"

    as_json = call(api, idp, "GET", path + "/report", headers={"Accept": "application/json"})
    assert as_json.json()["run"] == run
    as_text = call(api, idp, "GET", path + "/report", headers={"Accept": "text/markdown"})
    assert as_text.headers["content-type"].startswith("text/markdown")
    assert run["run_id"] in as_text.text
    assert resolve(cloud.records, run["run_id"]) == run["run_id"]


def test_fresh_urls_replace_expired_ones_for_declared_paths(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    index = bundle.index().model_dump(mode="json")
    upload_id = call(api, idp, "POST", "/uploads", json={"index": index}).json()["upload_id"]
    fresh = call(api, idp, "POST", f"/uploads/{upload_id}/urls", json={"paths": ["brief.md"]})
    assert fresh.status_code == 200
    (item,) = fresh.json()["files"]
    sent = httpx2.put(item["url"], content=bundle.files["brief.md"], headers=item["headers"])
    assert sent.status_code == 200
    undeclared = call(
        api, idp, "POST", f"/uploads/{upload_id}/urls", json={"paths": ["elsewhere.txt"]}
    )
    assert undeclared.status_code == 422


def test_deleting_an_upload_is_repeatable(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    upload_id = upload(api, idp, bundle)
    assert call(api, idp, "DELETE", f"/uploads/{upload_id}").status_code == 204
    assert call(api, idp, "DELETE", f"/uploads/{upload_id}").status_code == 204
    assert call(api, idp, "DELETE", "/uploads/not-an-upload").status_code == 204


def test_a_poller_passing_next_as_after_gets_only_later_events(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = queue_upload(api, idp, "polled", bundle).json()["run"]
    path = f"/runs/{run['run_id']}/events"
    first = call(api, idp, "GET", path).json()
    assert len(first["items"]) == 1
    caught_up = call(api, idp, "GET", path, params={"after": first["next"]}).json()
    assert caught_up == {"items": [], "next": first["next"]}
    record = cloud.records.run(run["run_id"])
    actor = Actor(kind=ActorKind.CONTROLLER, id="test")
    cloud.records.advance(
        record, RunState.RUNNING, actor=actor, at=datetime.now(UTC), rationale="a worker started"
    )
    later = call(api, idp, "GET", path, params={"after": first["next"]}).json()
    assert [item["new_state"] for item in later["items"]] == ["running"]
    again = call(api, idp, "GET", path, params={"after": later["next"]}).json()
    assert again == {"items": [], "next": later["next"]}


def test_events_after_the_end_echo_the_cursor_and_a_malformed_after_is_400(
    api: str, idp: FakeIdp, bundle: Bundle
) -> None:
    run = queue_upload(api, idp, "beyond", bundle).json()["run"]
    path = f"/runs/{run['run_id']}/events"
    beyond = call(api, idp, "GET", path, params={"after": 40}).json()
    assert beyond == {"items": [], "next": "40"}
    for bad in ("abc", "-1", "1.5", ""):
        response = call(api, idp, "GET", path, params={"after": bad})
        assert response.status_code == 400, bad
        assert response.json()["error"]["code"] == "malformed_request"


def _advance_oldest(cloud: Backend, run_id: str) -> None:
    cloud.records.advance(
        cloud.records.run(run_id),
        RunState.RUNNING,
        actor=Actor(kind=ActorKind.CONTROLLER, id="test"),
        at=datetime.now(UTC),
        rationale="a worker started",
    )


def test_a_state_filter_looks_across_pages_for_a_match(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    oldest = queue_upload(api, idp, "k0", bundle).json()["run"]["run_id"]
    sha = bundle.index().content_sha256
    for number in range(1, 5):
        queue(api, idp, f"k{number}", content_sha256=sha)
    _advance_oldest(cloud, oldest)
    page = call(api, idp, "GET", "/runs", params={"state": "running", "limit": 2}).json()
    assert [item["run"]["run_id"] for item in page["items"]] == [oldest]
    assert page["next"] is None


def test_a_state_filter_stops_after_ten_pages_and_resumes_from_its_cursor(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    oldest = queue_upload(api, idp, "k0", bundle).json()["run"]["run_id"]
    sha = bundle.index().content_sha256
    for number in range(1, 12):
        queue(api, idp, f"k{number}", content_sha256=sha)
    _advance_oldest(cloud, oldest)
    params = {"state": "running", "limit": 1}
    first = call(api, idp, "GET", "/runs", params=params).json()
    assert first["items"] == []
    assert first["next"] is not None
    second = call(api, idp, "GET", "/runs", params={**params, "before": first["next"]}).json()
    assert [item["run"]["run_id"] for item in second["items"]] == [oldest]
    assert second["next"] is None


def test_an_attempts_evidence_in_the_bucket_shows_its_cost_in_detail_and_report(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = queue_upload(api, idp, "metered", bundle).json()["run"]
    task = make_task(cloud.records, run["run_id"])
    attempt = make_attempt(cloud.records, task, 1)
    evidence = {
        "run_id": run["run_id"],
        "task_id": task.task_id,
        "attempt_id": attempt.attempt_id,
        "model": "claude-sonnet-5-5",
        "effort": "medium",
        "turns": 3,
        "requests": 2,
        "input_tokens": 9048,
        "output_tokens": 84,
        "ledger_usd": "0.023444",
    }
    cloud.evidence.write(
        run["run_id"], task.task_id, attempt.attempt_id, json.dumps(evidence).encode()
    )
    path = f"/runs/{run['run_id']}"
    detail = call(api, idp, "GET", path).json()
    held = next(item for item in detail["tasks"] if item["id"] == task.task_id)
    assert held["attempts"][0]["evidence"]["ledger_usd"] == "0.023444"
    report = call(api, idp, "GET", path + "/report").json()
    reported = next(item for item in report["tasks"] if item["id"] == task.task_id)
    assert reported["attempts"][0]["evidence"]["ledger_usd"] == "0.023444"
    text = call(api, idp, "GET", path + "/report", headers={"Accept": "text/markdown"}).text
    assert "0.023444" in text
