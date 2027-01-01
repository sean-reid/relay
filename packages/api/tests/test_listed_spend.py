"""What GET /runs says running attempts have spent, on both stores, and what it reads to say it."""

import json
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from idp_fixture import FakeIdp
from spend_fixture import evidence

from api_server import access_token, make_app, serve
from bundle_fixture import Bundle
from records_fixture import make_attempt, make_task, move, submit_run
from relay_api.live_view import LIVE_RUNS, listed_live
from relay_domain.progress import STALE_AFTER, LiveStatus, LiveStep
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.backend import Backend, open_backend
from relay_store.calls import watch
from relay_store.summary import refresh

TASKS = ("api", "cli", "guide")


@pytest.fixture(params=["local", pytest.param("cloud", marks=pytest.mark.docker)])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    if request.param == "local":
        return open_backend(tmp_path / "store")
    found: Backend = request.getfixturevalue("cloud")
    return found


def queued(backend: Backend, bundle: Bundle, number: int) -> str:
    at = datetime(2026, 11, 25, 12, 0, tzinfo=UTC) + timedelta(minutes=number)
    return submit_run(backend.records, bundle, f"key-{number}", at)


def work(backend: Backend, run_id: str, **said: timedelta) -> None:
    """Start the run with a task under way for each name, its record written `said` ago."""
    records = backend.records
    move(records, records.run(run_id), RunState.RUNNING)
    now = datetime.now(UTC)
    for task_id, ago in said.items():
        task = make_task(records, run_id, task_id)
        attempt = make_attempt(records, task, 1)
        move(records, move(records, task, TaskState.READY), TaskState.RUNNING)
        move(records, attempt, AttemptState.RUNNING)
        records.save_live(
            LiveStatus(
                schema_version="1.0",
                run_id=run_id,
                task_id=task_id,
                attempt=1,
                step=LiveStep.WORKING,
                started_at=now - timedelta(minutes=6),
                at=now - ago,
                requests=2,
                spent_nanos=420_000_000,
            )
        )
    assert refresh(records, backend.evidence, run_id) is None


@pytest.fixture
def stored(backend: Backend, bundle: Bundle) -> Backend:
    bundle.store_in(backend.inputs)
    return backend


def spend(backend: Backend) -> dict[str, dict[str, Any]]:
    """What the route adds to the first page, from the same three reads it makes."""
    runs = backend.records.runs(50).runs
    summaries = backend.records.summaries([run.run_id for run in runs])
    return listed_live(backend.records, runs, summaries)


def test_a_running_run_has_what_its_attempts_have_spent(stored: Backend, bundle: Bundle) -> None:
    fresh, silent, waiting = (queued(stored, bundle, number) for number in range(3))
    now = timedelta()
    work(stored, fresh, api=now, cli=now, guide=now)
    work(stored, silent, api=now, cli=STALE_AFTER * 2)

    assert spend(stored) == {
        fresh: {"spent_usd": "1.26", "stale": False},
        silent: {"spent_usd": "0.84", "stale": True},
    }
    assert waiting not in spend(stored)


def test_a_run_that_ended_is_not_read_though_its_summary_counts_a_running_task(
    stored: Backend, bundle: Bundle
) -> None:
    run_id = queued(stored, bundle, 0)
    work(stored, run_id, api=timedelta())
    move(stored.records, stored.records.run(run_id), RunState.CANCELLED)
    assert spend(stored) == {}


def test_only_the_newest_busy_runs_are_read(stored: Backend, bundle: Bundle) -> None:
    ids = [queued(stored, bundle, number) for number in range(LIVE_RUNS + 2)]
    for run_id in ids:
        work(stored, run_id, api=timedelta())
    assert set(spend(stored)) == set(ids[2:])


def said(run_id: str, attempt: int, step: LiveStep, nanos: int, task_id: str = "api") -> LiveStatus:
    now = datetime.now(UTC)
    return LiveStatus(
        schema_version="1.0",
        run_id=run_id,
        task_id=task_id,
        attempt=attempt,
        step=step,
        started_at=now,
        at=now,
        requests=1,
        spent_nanos=nanos,
    )


def recorded(backend: Backend, run_id: str, number: int, settled: str) -> None:
    item = evidence(run_id, "api", number, settled=settled)
    backend.evidence.write(run_id, "api", item.attempt_id, item.model_dump_json().encode())


def total(backend: Backend, run_id: str) -> Decimal:
    """What the card adds up: the saved summary and the live spend the list sends."""
    live = spend(backend).get(run_id, {}).get("spent_usd", "0")
    return backend.records.summaries([run_id])[run_id].settled_usd + Decimal(live)


def test_a_review_under_way_is_counted_while_its_task_is_verifying(
    stored: Backend, bundle: Bundle
) -> None:
    records = stored.records
    run_id = queued(stored, bundle, 0)
    move(records, records.run(run_id), RunState.RUNNING)
    task = make_task(records, run_id, "api")
    worked = move(records, make_attempt(records, task, 1), AttemptState.RUNNING)
    recorded(stored, run_id, 1, "0.22")
    move(records, worked, AttemptState.SUBMITTED)
    task = move(records, move(records, task, TaskState.READY), TaskState.RUNNING)
    move(records, task, TaskState.VERIFYING)
    move(records, make_attempt(records, task, 2), AttemptState.RUNNING)
    records.save_live(said(run_id, 2, LiveStep.REVIEWING, 420_000_000))
    assert refresh(records, stored.evidence, run_id) is None

    assert spend(stored) == {run_id: {"spent_usd": "0.42", "stale": False}}
    assert total(stored, run_id) == Decimal("0.64")


def test_an_attempt_is_counted_once_from_its_start_to_its_end(
    stored: Backend, bundle: Bundle
) -> None:
    records = stored.records
    run_id = queued(stored, bundle, 0)
    move(records, records.run(run_id), RunState.RUNNING)
    task = make_task(records, run_id, "api")
    attempt = move(records, make_attempt(records, task, 1), AttemptState.RUNNING)
    move(records, move(records, task, TaskState.READY), TaskState.RUNNING)

    def totals() -> Decimal:
        assert refresh(records, stored.evidence, run_id) is None
        return total(stored, run_id)

    records.save_live(said(run_id, 1, LiveStep.WORKING, 420_000_000))
    assert totals() == Decimal("0.42")
    recorded(stored, run_id, 1, "0.42")
    assert totals() == Decimal("0.42")
    records.save_live(said(run_id, 1, LiveStep.FINISHED, 420_000_000))
    assert totals() == Decimal("0.42")
    move(records, attempt, AttemptState.SUBMITTED)
    assert totals() == Decimal("0.42")


def test_a_finished_record_is_never_called_stale(stored: Backend, bundle: Bundle) -> None:
    run_id = queued(stored, bundle, 0)
    work(stored, run_id, api=timedelta())
    last = said(run_id, 1, LiveStep.FINISHED, 420_000_000)
    stored.records.save_live(last.model_copy(update={"at": last.at - STALE_AFTER * 2}))
    assert spend(stored) == {run_id: {"spent_usd": "0.42", "stale": False}}


def listed(api: str, idp: FakeIdp) -> dict[str, dict[str, Any]]:
    headers = {"Authorization": f"Bearer {access_token(idp)}"}
    response = httpx2.get(f"{api}/runs", headers=headers, timeout=60)
    assert response.status_code == 200, response.text
    return {item["run"]["run_id"]: item for item in response.json()["items"]}


@pytest.mark.docker
def test_the_list_route_adds_live_to_a_busy_run_and_nothing_else(
    cloud: Backend, idp: FakeIdp, bundle: Bundle
) -> None:
    bundle.store_in(cloud.inputs)
    busy, waiting = (queued(cloud, bundle, number) for number in range(2))
    work(cloud, busy, api=timedelta(), cli=timedelta(), guide=timedelta())
    with serve(make_app(cloud, idp)) as api:
        items = listed(api, idp)
    assert items[busy]["live"] == {"spent_usd": "1.26", "stale": False}
    assert set(items[busy]) == {"run", "summary", "live"}
    assert set(items[waiting]) == {"run", "summary"}


@pytest.mark.docker
@pytest.mark.parametrize(
    ("runs", "busy", "calls"),
    [(1, 0, 2), (1, 1, 4), (10, 3, 6), (50, 3, 6), (50, LIVE_RUNS + 2, LIVE_RUNS + 3)],
)
def test_the_list_reads_one_query_for_each_busy_run_and_one_batch(
    cloud: Backend, idp: FakeIdp, bundle: Bundle, runs: int, busy: int, calls: int
) -> None:
    bundle.store_in(cloud.inputs)
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    watch(cloud.evidence.client, "s3")  # type: ignore[attr-defined]
    for number in range(runs):
        run_id = queued(cloud, bundle, number)
        if number < busy:
            work(cloud, run_id, **dict.fromkeys(TASKS, timedelta()))
    lines: list[str] = []
    with serve(make_app(cloud, idp, log_line=lines.append)) as api:
        listed(api, idp)
        deadline = time.monotonic() + 5
        while not lines and time.monotonic() < deadline:
            time.sleep(0.005)
    line = json.loads(lines[-1])
    assert (line["ddb_calls"], line["s3_calls"]) == (calls, 0), line
