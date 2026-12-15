"""The run detail the API serves for a run that carries tasks or splits one, over both stores."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from carry_support import WITHOUT_GUIDE, Clock, again, first, installing, record_of, work
from carry_support import backend as backend
from idp_fixture import FakeIdp
from local_api import local_app
from slice_support import GOOD, PLANNED, SPLIT, metered, submit_slice_to

from api_server import access_token, call, make_app, serve, unreachable_inputs
from relay_api.deps import Services
from relay_api.reports import carry_view
from relay_cli.carry import CarryFrom
from relay_cli.remote import ApiClient
from relay_domain.carry import CARRY_FILE
from relay_store.backend import Backend
from relay_store.calls import counting
from relay_store.errors import StoreUnavailableError
from relay_store.local import FILES_DIR, LocalStore
from relay_store.report import build, status
from relay_store.s3 import S3Inputs
from relay_store.s3_uploads import cache_path, inputs_prefix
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


def overwrite(backend: Backend, run_id: str, data: bytes) -> None:
    """Replace the stored carry record with `data`, and drop any copy the API process kept."""
    revision = backend.records.run(run_id).input_revision
    inputs = backend.inputs
    if isinstance(inputs, S3Inputs):
        key = f"{inputs_prefix(revision)}{FILES_DIR}/{CARRY_FILE}"
        inputs.client.put_object(Bucket=inputs.bucket, Key=key, Body=data)
        cache_path(inputs.cache, revision, CARRY_FILE).unlink(missing_ok=True)
    else:
        path = inputs.input_file(revision, CARRY_FILE)
        path.chmod(0o644)
        path.write_bytes(data)


def carrying_run(backend: Backend, repo: Repo, clock: Clock) -> str:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    return again(backend, repo, earlier)


def test_a_carry_record_that_is_not_json_is_flagged_and_the_run_still_answers(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = carrying_run(backend, repo, clock)
    overwrite(backend, run_id, b"{broken")

    body = detail(backend, run_id)

    assert body["carry_damaged"] is True
    assert "carry" not in body
    assert [task["id"] for task in body["tasks"]] == ["api", "cli", "guide"]


def test_a_carry_record_that_fails_validation_is_flagged(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    if isinstance(backend.inputs, S3Inputs):
        pytest.skip("the cloud store checks each file against its index, so it cannot hold this")
    run_id = carrying_run(backend, repo, clock)
    stored = record_of(backend, run_id).model_dump(mode="json")
    stored["merge_untried"] = True
    stored["schema_version"] = "1.0"
    overwrite(backend, run_id, json.dumps(stored).encode())

    body = detail(backend, run_id)

    assert body["carry_damaged"] is True
    assert "carry" not in body


def test_a_reopened_reason_comes_through_with_control_characters_removed(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    if isinstance(backend.inputs, S3Inputs):
        pytest.skip("the cloud store checks each file against its index, so it cannot hold this")
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier, acceptance=slower)
    stored = record_of(backend, run_id).model_dump(mode="json")
    stored["open"][0]["reason"] = "red \x1b[31mtext\u202e"
    overwrite(backend, run_id, json.dumps(stored).encode())

    body = detail(backend, run_id)

    assert body["carry"]["reopened"][0]["reason"] == "red [31mtext"
    assert "carry_damaged" not in body


def test_a_run_whose_carry_was_prepared_through_the_api_says_the_merge_was_untried(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        client = ApiClient(url, lambda: access_token(idp))
        run_id = submit_slice_to(
            repo, backend.records, backend.inputs, carry_from=CarryFrom(earlier, client=client)
        )

    body = detail(backend, run_id)

    assert body["carry"]["merge_untried"] is True
    assert "carry_damaged" not in body


def test_a_store_that_cannot_answer_raises_and_is_not_read_as_a_run_without_carry(
    backend: Backend, repo: Repo, clock: Clock, tmp_path: Any
) -> None:
    if not isinstance(backend.inputs, S3Inputs):
        pytest.skip("the file store has no outage to meet")
    run_id = carrying_run(backend, repo, clock)
    data = {"run": backend.records.run(run_id).model_dump(mode="json")}
    stores = cast(Services, SimpleNamespace(inputs=unreachable_inputs(tmp_path / "away")))
    with pytest.raises(StoreUnavailableError):
        carry_view(stores, data)


def test_a_run_without_carry_costs_one_index_read_and_the_next_costs_none(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = first(backend, repo, clock)
    data = {"run": backend.records.run(run_id).model_dump(mode="json")}
    stores = cast(Services, SimpleNamespace(inputs=backend.inputs))
    if isinstance(backend.inputs, S3Inputs):
        backend.inputs.keep_verified(8)
    with counting() as cold:
        assert carry_view(stores, data) == (None, False)
    with counting() as warm:
        assert carry_view(stores, data) == (None, False)
    assert cold.count["s3"] <= 1
    assert warm.count["s3"] == 0


def test_a_task_reopened_when_the_run_starts_says_why_in_the_detail_and_the_report(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)

    work(
        backend,
        run_id,
        clock,
        metered(backend.evidence, GOOD),
        dependencies=installing({"shell@project": "b" * 64}),
    )

    why = "dependencies changed in environment shell@project"
    assert record_of(backend, run_id).open == ()
    body = detail(backend, run_id)
    assert body["carry"]["reopened"] == [
        {"id": "api", "reason": why},
        {"id": "cli", "reason": why},
        {"id": "guide", "reason": "its dependency api stays open"},
    ]
    held = {task.task_id: task for task in backend.records.tasks(run_id)}
    assert held["api"].reopened == why
    text = status(build(backend.records, backend.inputs, backend.evidence, run_id))
    assert f"reopened: {why}" in text
    assert text.count("reopened:") == 3
