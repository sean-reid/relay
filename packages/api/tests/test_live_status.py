"""Run detail's live status, from the worker that writes it to the answer the page reads."""

import json
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx2
import pytest
from idp_fixture import FakeIdp
from scripted import ScriptedSandbox, writes

from api_server import access_token, make_app, serve
from bundle_fixture import COMMIT, Bundle
from records_fixture import make_attempt, make_task, move, submit_run
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.progress import STALE_AFTER, LiveStatus, LiveStep
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.tasks import AttemptRecord
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Serving, run_app, serving
from relay_store.backend import Backend
from relay_store.calls import watch
from relay_worker import SdkWorker, live
from repo_fixture import isolated_git

pytestmark = pytest.mark.docker

TASK = "rust-implementation"


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Iterator[Serving]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    with (
        run_app(FakeUpstream().app) as port,
        serving(api_base=f"http://127.0.0.1:{port}", count_tokens=_count) as handle,
    ):
        yield handle


@pytest.fixture
def running(cloud: Backend, bundle: Bundle) -> AttemptRecord:
    """A running run whose first task has a running attempt."""
    run_id = submit_run(cloud.records, bundle)
    run = cloud.records.run(run_id)
    for state in (RunState.PREFLIGHT, RunState.RUNNING):
        run = move(cloud.records, run, state)
    task = make_task(cloud.records, run_id, TASK)
    attempt = make_attempt(cloud.records, task, 1)
    move(cloud.records, move(cloud.records, task, TaskState.READY), TaskState.RUNNING)
    return move(cloud.records, attempt, AttemptState.RUNNING)


def detail(api: str, idp: FakeIdp, run_id: str) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {access_token(idp)}"}
    response = httpx2.get(f"{api}/runs/{run_id}", headers=headers, timeout=60)
    assert response.status_code == 200, response.text
    found: dict[str, Any] = response.json()
    return found


def status(attempt: AttemptRecord, **changes: Any) -> LiveStatus:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": attempt.run_id,
        "task_id": attempt.task_id,
        "attempt": attempt.number,
        "step": LiveStep.WORKING,
        "started_at": now - timedelta(minutes=6),
        "at": now,
        "requests": 2,
        "spent_nanos": 420_000_000,
    }
    return LiveStatus(**fields | changes)


def test_the_worker_writes_what_run_detail_answers(
    cloud: Backend,
    bundle: Bundle,
    idp: FakeIdp,
    gateway: Serving,
    running: AttemptRecord,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live, "WRITE_EVERY", timedelta(0))
    monkeypatch.setattr(live, "SAMPLE_SECONDS", 0.05)
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    task = next(task for task in manifest.tasks if task.id == TASK)
    seen: dict[str, Any] = {}

    def call_the_model(tree: Path, out: Path) -> int | None:
        answer = httpx2.post(
            f"{gateway.base_url}/v1/messages",
            json={
                "model": "claude-sonnet-5-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "hello"}],
            },
            headers={
                "anthropic-version": "2023-06-01",
                "Authorization": f"Bearer {sandbox.current['token']}",
            },
            timeout=60,
        )
        assert answer.status_code == 200, answer.text
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            seen.update(detail(api, idp, running.run_id))
            found = seen.get("live", [{}])[0]
            if found.get("requests") == 1 and not found["calling"]:
                break
            time.sleep(0.05)
        return writes()(tree, out)

    sandbox = ScriptedSandbox(call_the_model)
    with isolated_git(tmp_path / "home"), serve(make_app(cloud, idp)) as api:
        tree = tmp_path / "tree"
        (tree / "src").mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", str(tree)], check=True)
        commit = Workspace(tmp_path / "workspace", datetime.now(UTC)).commit_all
        (tree / "src/api.txt").write_text("nothing yet\n")
        commit(tree, "initial")
        worker = SdkWorker(
            sandbox,
            gateway,
            commit,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=Decimal("50"),
            evidence_dir=tmp_path / "evidence",
            live=cloud.records.save_live,
        )
        worker.work(
            Assignment(
                run_id=running.run_id,
                task=task,
                attempt_id=running.attempt_id,
                number=running.number,
                route_policy=task.route_policy,
                rung=0,
                base_commit=COMMIT,
                tree=tree,
                brief="Implement it.",
            )
        )
        after = detail(api, idp, running.run_id)

    (entry,) = seen["live"]
    assert (entry["task_id"], entry["attempt"], entry["step"]) == (TASK, 1, "working")
    assert (entry["requests"], entry["calling"], entry["stale"]) == (1, False, False)
    assert Decimal(entry["spent_usd"]) > 0
    assert entry["last_request_at"] is not None
    assert "live" not in after
    (finished,) = cloud.records.live(running.run_id)
    assert finished.step is LiveStep.FINISHED


def test_a_silent_attempt_is_marked_stale_and_not_hidden(
    cloud: Backend, idp: FakeIdp, running: AttemptRecord
) -> None:
    quiet = datetime.now(UTC) - STALE_AFTER - timedelta(seconds=30)
    cloud.records.save_live(status(running, at=quiet))
    with serve(make_app(cloud, idp)) as api:
        (entry,) = detail(api, idp, running.run_id)["live"]
    assert (entry["stale"], entry["spent_usd"]) == (True, "0.420000000")
    assert set(entry) == {
        "task_id",
        "attempt",
        "step",
        "started_at",
        "at",
        "last_request_at",
        "calling",
        "requests",
        "spent_usd",
        "stale",
    }


@pytest.mark.parametrize("change", [{"step": LiveStep.FINISHED}, {"attempt": 2}])
def test_a_record_that_is_not_about_the_running_attempt_is_left_out(
    cloud: Backend, idp: FakeIdp, running: AttemptRecord, change: dict[str, Any]
) -> None:
    cloud.records.save_live(status(running, **change))
    with serve(make_app(cloud, idp)) as api:
        assert "live" not in detail(api, idp, running.run_id)


@contextmanager
def counted(cloud: Backend, idp: FakeIdp, run_id: str) -> Iterator[Callable[[], int]]:
    """The DynamoDB calls one request for the run's detail makes."""
    lines: list[str] = []
    with serve(make_app(cloud, idp, log_line=lines.append)) as api:

        def calls() -> int:
            detail(api, idp, run_id)
            before = len(lines)
            detail(api, idp, run_id)
            deadline = time.monotonic() + 5
            while len(lines) == before and time.monotonic() < deadline:
                time.sleep(0.005)
            return int(json.loads(lines[-1])["ddb_calls"])

        yield calls


def test_the_status_costs_one_query_and_only_while_an_attempt_runs(
    cloud: Backend, idp: FakeIdp, running: AttemptRecord
) -> None:
    watch(cloud.records.client, "dynamodb")  # type: ignore[attr-defined]
    cloud.records.save_live(status(running))
    with counted(cloud, idp, running.run_id) as calls:
        working = calls()
        move(cloud.records, running, AttemptState.SUBMITTED)
        idle = calls()
    assert working == idle + 1
