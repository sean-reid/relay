"""The run detail the API serves for a run that carries tasks or splits one, over both stores."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx2
from carry_support import WITHOUT_GUIDE, Clock, again, first, work
from carry_support import backend as backend
from idp_fixture import FakeIdp
from local_api import local_app
from slice_support import GOOD, PLANNED, SPLIT, metered, submit_slice_to

from api_server import call, make_app, serve
from relay_store.backend import Backend
from relay_store.local import LocalStore
from repo_fixture import Repo


@contextmanager
def api_over(backend: Backend, idp: FakeIdp) -> Iterator[str]:
    records = backend.records
    served = (
        local_app(backend, records, idp)
        if isinstance(records, LocalStore)
        else make_app(backend, idp)
    )
    with serve(served) as url:
        yield url


def detail(backend: Backend, run_id: str) -> dict[str, Any]:
    with FakeIdp() as idp, api_over(backend, idp) as url:
        found: httpx2.Response = call(url, idp, "GET", f"/runs/{run_id}")
    assert found.status_code == 200, found.text
    body: dict[str, Any] = found.json()
    return body


def slower(checks: dict[str, Any]) -> None:
    checks["checks"][0]["timeout_seconds"] = 31


def task_of(body: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(task for task in body["tasks"] if task["id"] == name)
    return found


def test_a_run_that_carries_says_from_where_and_what_was_spent(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    carrying = again(backend, repo, earlier)
    work(backend, carrying, clock, metered(backend.evidence, GOOD))

    body = detail(backend, carrying)

    assert body["carry"] == {
        "from_run": earlier,
        "merge_untried": False,
        "carried": [
            {
                "id": name,
                "from_run": earlier,
                "from_task": name,
                "attempt": f"{name}-1",
                "spent_usd": "0.0125",
            }
            for name in ("api", "cli")
        ],
        "reopened": [],
    }
    record = task_of(body, "api")["record"]
    assert record["carried"]["run_id"] == earlier
    assert record["carried"]["attempt_id"] == "api-1"
    assert "carried" not in task_of(body, "guide")["record"]


def test_a_task_whose_check_changed_is_reopened_with_the_reason_recorded(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    carrying = again(backend, repo, earlier, acceptance=slower)

    body = detail(backend, carrying)

    assert [item["id"] for item in body["carry"]["carried"]] == ["cli"]
    assert body["carry"]["reopened"] == [
        {"id": "api", "reason": "check api-has-reach changed"},
        {"id": "guide", "reason": "its dependency api reopens"},
    ]


def test_a_run_that_carries_nothing_has_no_carry_block(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    assert "carry" not in detail(backend, earlier)


def test_a_split_task_gives_its_plan_and_the_sub_task_that_joined_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, fixture=SPLIT)
    work(backend, run_id, clock, metered(backend.evidence, PLANNED))

    body = detail(backend, run_id)

    parent = task_of(body, "api")
    assert parent["plan"]["tasks"] == ["api-reach", "api-state", "api-join"]
    assert parent["plan"]["summary"] == PLANNED.plans["api"].summary
    assert parent["record"]["joined_by"] == "api-join"
    assert [task["id"] for task in body["tasks"]] == [
        "api",
        "api-reach",
        "api-state",
        "api-join",
        "guide",
    ]
    assert "plan" not in task_of(body, "guide")
    assert "carry" not in body
