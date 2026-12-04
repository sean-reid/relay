from datetime import timedelta
from typing import Any

import pytest
from idp_fixture import FakeIdp
from spend_fixture import attempted, evidence, keep, queued

from api_server import call, make_app, serve
from bundle_fixture import Bundle
from records_fixture import make_attempt, make_task
from relay_domain.states import AttemptState
from relay_store.backend import Backend

pytestmark = pytest.mark.docker

FIELDS = {
    "run_id",
    "project_id",
    "task_id",
    "attempt_id",
    "number",
    "state",
    "route_policy",
    "rung",
    "escalated_from",
    "model",
    "effort",
    "chosen_by",
    "turns",
    "requests",
    "input_tokens",
    "output_tokens",
    "ledger_usd",
    "detail",
    "at",
}


def decisions(api: str, idp: FakeIdp, path: str = "/decisions", **params: Any) -> Any:
    return call(api, idp, "GET", path, params=params)


def three_runs(api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend) -> list[str]:
    runs = [queued(api, idp, bundle, f"run-{number}") for number in range(3)]
    for number, run_id in enumerate(runs):
        attempted(cloud, run_id, 1, AttemptState.REJECTED, minutes=100 * number)
        attempted(cloud, run_id, 2, AttemptState.ACCEPTED, minutes=100 * number + 10)
        keep(cloud, evidence(run_id, "rust-implementation", 2, settled="0.5", effort="high"))
    return runs


def test_decisions_list_attempts_newest_first_with_the_contract_fields(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    runs = three_runs(api, idp, bundle, cloud)
    body = decisions(api, idp).json()
    assert body["next"] is None
    items = body["items"]
    assert [(item["run_id"], item["number"]) for item in items] == [
        (run_id, number) for run_id in reversed(runs) for number in (2, 1)
    ]
    assert all(set(item) == FIELDS for item in items)
    accepted = items[0]
    assert accepted | {"at": None} == {
        "run_id": runs[2],
        "project_id": "finite-model-demo",
        "task_id": "rust-implementation",
        "attempt_id": "rust-implementation-2",
        "number": 2,
        "state": "accepted",
        "route_policy": "standard-code@1",
        "rung": 0,
        "escalated_from": None,
        "model": "claude-sonnet-5-5",
        "effort": "high",
        "chosen_by": "static_table",
        "turns": 4,
        "requests": 3,
        "input_tokens": 1200,
        "output_tokens": 80,
        "ledger_usd": "0.50",
        "detail": "",
        "at": None,
    }
    assert accepted["at"].endswith("Z")


def test_an_attempt_reports_the_policy_it_ran_under_not_its_tasks(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "run-escalated")
    attempted(cloud, run_id, 1, AttemptState.REJECTED, route_policy="standard-code@1")
    attempted(
        cloud, run_id, 2, AttemptState.ACCEPTED, minutes=10, route_policy="top-code@1", rung=1
    )
    items = decisions(api, idp, f"/runs/{run_id}/decisions").json()["items"]
    assert {item["number"]: item["route_policy"] for item in items} == {
        1: "standard-code@1",
        2: "top-code@1",
    }


def test_a_rung_1_attempt_says_which_policy_failed_before_it_ran(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run_id = queued(api, idp, bundle, "run-from")
    attempted(cloud, run_id, 1, AttemptState.REJECTED, route_policy="standard-code@1")
    attempted(
        cloud, run_id, 2, AttemptState.ACCEPTED, minutes=10, route_policy="top-code@1", rung=1
    )
    items = decisions(api, idp, f"/runs/{run_id}/decisions").json()["items"]
    found = {item["number"]: (item["rung"], item["escalated_from"]) for item in items}
    assert found == {1: (0, None), 2: (1, "standard-code@1")}


def test_an_attempt_without_evidence_has_null_model_and_usage(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    runs = three_runs(api, idp, bundle, cloud)
    (rejected,) = [
        item
        for item in decisions(api, idp, f"/runs/{runs[0]}/decisions").json()["items"]
        if item["number"] == 1
    ]
    assert rejected["state"] == "rejected"
    assert rejected["route_policy"] == "standard-code@1"
    assert rejected["chosen_by"] == "static_table"
    for name in ("model", "effort", "turns", "requests", "input_tokens", "output_tokens"):
        assert rejected[name] is None
    assert rejected["ledger_usd"] is None


def test_a_page_covers_whole_runs_and_next_is_the_runs_cursor(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    runs = three_runs(api, idp, bundle, cloud)
    first = decisions(api, idp, limit=2).json()
    assert {item["run_id"] for item in first["items"]} == {runs[2], runs[1]}
    assert len(first["items"]) == 4
    assert first["next"] is not None
    second = decisions(api, idp, limit=2, before=first["next"]).json()
    assert {item["run_id"] for item in second["items"]} == {runs[0]}
    assert second["next"] is None


def test_evidence_is_read_only_for_the_runs_in_the_page(
    idp: FakeIdp,
    api: str,
    bundle: Bundle,
    cloud: Backend,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runs = three_runs(api, idp, bundle, cloud)
    read: list[str] = []
    real = cloud.evidence.read_all

    def spy(run_id: str) -> Any:
        read.append(run_id)
        return real(run_id)

    monkeypatch.setattr(cloud.evidence, "read_all", spy)
    with serve(make_app(cloud, idp)) as spied:
        assert decisions(spied, idp, limit=1).status_code == 200
    assert read == [runs[2]]


def test_a_runs_decisions_hold_only_that_runs_attempts(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    runs = three_runs(api, idp, bundle, cloud)
    body = decisions(api, idp, f"/runs/{runs[1]}/decisions").json()
    assert body["next"] is None
    assert [(item["run_id"], item["number"]) for item in body["items"]] == [
        (runs[1], 2),
        (runs[1], 1),
    ]


def test_a_run_with_no_attempts_has_no_decisions(api: str, idp: FakeIdp, bundle: Bundle) -> None:
    run = queued(api, idp, bundle, "idle")
    assert decisions(api, idp, f"/runs/{run}/decisions").json() == {"items": [], "next": None}


@pytest.mark.parametrize("run_id", ["0" * 40, "not-a-run"])
def test_decisions_of_an_unknown_run_are_a_404(api: str, idp: FakeIdp, run_id: str) -> None:
    response = decisions(api, idp, f"/runs/{run_id}/decisions")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "unknown_run"


def test_a_malformed_cursor_is_a_400(api: str, idp: FakeIdp) -> None:
    response = decisions(api, idp, before="garbage")
    assert response.status_code == 400


def test_attempts_a_microsecond_apart_sort_on_the_time_not_its_text(
    api: str, idp: FakeIdp, bundle: Bundle, cloud: Backend
) -> None:
    run = queued(api, idp, bundle, "close")
    task = make_task(cloud.records, run)
    earlier = make_attempt(cloud.records, task, 1)
    assert earlier.updated_at.microsecond == 0
    later = earlier.model_copy(
        update={
            "attempt_id": "rust-implementation-2",
            "number": 2,
            "updated_at": earlier.updated_at + timedelta(microseconds=1),
        }
    )
    cloud.records.create(later)
    for path in (f"/runs/{run}/decisions", "/decisions"):
        items = decisions(api, idp, path).json()["items"]
        assert [item["attempt_id"] for item in items] == [
            "rust-implementation-2",
            "rust-implementation-1",
        ]
