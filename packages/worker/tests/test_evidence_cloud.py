"""Evidence on the cloud backend: DynamoDB Local for records and the S3 server for evidence."""

import json
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripted import REPORT, ScriptedSandbox
from slice_support import init_repo, submit_slice_to

import s3_server
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_domain.manifest import RunManifest
from relay_domain.states import RunState
from relay_gateway.admission import month_scope
from relay_gateway.serve import Serving
from relay_store.backend import Backend
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence
from relay_store.evidence_s3 import S3Evidence
from relay_store.report import build
from relay_worker import SdkWorker
from relay_worker.evidence_sync import upload_missing
from relay_worker.models import Evidence
from relay_worker.run import work_run
from relay_worker.spend import prior_spend

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
MONTH = "2026-11"
LIMIT = Decimal("50.00")


def _first_task(run: dict[str, Any]) -> None:
    run["tasks"] = run["tasks"][:1]
    run["execution"]["max_semantic_attempts_per_task"] = 1


def _only_its_check(checks: dict[str, Any]) -> None:
    checks["checks"] = checks["checks"][:1]


@pytest.fixture
def run_id(cloud: Backend, tmp_path: Path) -> str:
    repo = init_repo(tmp_path / "project")
    return submit_slice_to(repo, cloud.records, cloud.inputs, _first_task, _only_its_check)


def _spend_and_write(
    sandbox: list[ScriptedSandbox], during: Callable[[], None] | None
) -> Callable[[Path, Path], int | None]:
    """An agent that makes one real model call through the gateway, then reports a candidate."""

    def behave(tree: Path, out: Path) -> int | None:
        call = sandbox[0].calls[-1]
        response = httpx.post(
            f"http://127.0.0.1:{call['gateway_port']}/v1/messages",
            json={
                "model": "claude-sonnet-5-5",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": "hello"}],
            },
            headers={
                "Authorization": f"Bearer {call['env']['RELAY_ATTEMPT_TOKEN']}",
                "anthropic-version": "2023-06-01",
            },
            timeout=30,
        )
        assert response.status_code == 200, response.text
        if during is not None:
            during()
        (tree / "src/api.txt").write_text("reach(start) lists every state reachable from start\n")
        (out / "session.json").write_text(json.dumps({"turns": 1, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(REPORT))
        return 0

    return behave


def _carry(
    backend: Backend,
    run_id: str,
    gateway: Serving,
    manifest: RunManifest,
    evidence: S3Evidence,
    during: Callable[[], None] | None = None,
) -> None:
    sandbox: list[ScriptedSandbox] = []
    sandbox.append(ScriptedSandbox(_spend_and_write(sandbox, during)))
    ticks = iter(range(100_000))
    carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        lambda workspace: SdkWorker(
            sandbox[0],
            gateway,
            workspace.commit_all,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=LIMIT,
            evidence_dir=backend.scratch.run_directory(run_id) / "evidence",
            evidence=evidence,
            month=MONTH,
        ),
        lambda: T0 + timedelta(seconds=next(ticks)),
    )


def _attempt_cost(backend: Backend, run_id: str) -> str | None:
    report = build(backend.records, backend.inputs, backend.evidence, run_id)
    (attempt,) = report["tasks"][0]["attempts"]
    evidence = attempt["evidence"]
    return None if evidence is None else str(evidence["ledger_usd"])


def test_a_report_and_the_spend_sums_see_an_attempt_after_the_local_scratch_is_gone(
    cloud: Backend,
    run_id: str,
    gateway: Serving,
    manifest: RunManifest,
) -> None:
    assert isinstance(cloud.evidence, S3Evidence)
    _carry(cloud, run_id, gateway, manifest, cloud.evidence)
    assert cloud.records.run(run_id).state is RunState.PUBLISHING

    shutil.rmtree(cloud.scratch.runs)

    cost = _attempt_cost(cloud, run_id)
    assert cost is not None
    assert Decimal(cost) > 0
    spend = prior_spend(cloud.evidence, run_id, ["api"], MONTH, lambda message: None)
    (stored,) = [found.data for found in cloud.evidence.read_all(run_id) if found.data]
    assert spend.run_nanos == spend.month_nanos == spend.task_nanos["api"] == stored["ledger_nanos"]
    assert spend.run_nanos > 0


def test_an_attempt_whose_upload_failed_still_ends_and_the_next_invocation_uploads_it(
    cloud: Backend,
    run_id: str,
    gateway: Serving,
    manifest: RunManifest,
    s3_endpoint: str,
) -> None:
    gone = S3Evidence("relay-no-such-bucket", s3_server.client_for(s3_endpoint))
    _carry(cloud, run_id, gateway, manifest, gone)

    assert cloud.records.run(run_id).state is RunState.PUBLISHING
    assert _attempt_cost(cloud, run_id) is None
    (log,) = (cloud.scratch.run_directory(run_id) / "evidence").rglob("*.log")
    assert "evidence was not uploaded" in log.read_text()

    assert upload_missing(FileEvidence(cloud.scratch), cloud.evidence) == ([], [])
    cost = _attempt_cost(cloud, run_id)
    assert cost is not None
    assert Decimal(cost) > 0
    assert upload_missing(FileEvidence(cloud.scratch), cloud.evidence) == ([], [])
    assert len(list(cloud.evidence.read_every())) == 1


@contextmanager
def _no_docker(monkeypatch: pytest.MonkeyPatch, seeded: dict[str, int]) -> Iterator[None]:
    class Recording:
        def seed(self, scope: str, nanos: int) -> None:
            seeded[scope] = nanos

    @contextmanager
    def serving(**options: Any) -> Iterator[Recording]:
        yield Recording()

    monkeypatch.setattr("relay_worker.run.available", lambda: True)
    monkeypatch.setattr("relay_worker.run.bind_address", lambda: "172.17.0.1")
    monkeypatch.setattr("relay_worker.run.build_image", lambda *a, **k: "image")
    monkeypatch.setattr("relay_worker.run.make_sandboxes", lambda: Sandboxes(None))
    monkeypatch.setattr("relay_worker.run.serving", serving)
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    yield


def test_the_worker_uploads_local_evidence_the_bucket_lacks_before_it_counts_spend(
    cloud: Backend, run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    month = datetime.now(UTC).strftime("%Y-%m")
    other = "99999999-aaaa-4bbb-8ccc-dddddddddddd"
    left = Evidence(
        run_id=other,
        task_id="api",
        attempt_id="api-1",
        number=1,
        model="claude-sonnet-5-5",
        effort="medium",
        max_output_tokens=1,
        max_turns=1,
        outcome="candidate",
        month=month,
        ledger_nanos=700,
    )
    FileEvidence(cloud.scratch).write(other, "api", "api-1", left.model_dump_json().encode())
    seeded: dict[str, int] = {}
    with _no_docker(monkeypatch, seeded):
        monkeypatch.setattr("relay_worker.run.carry", lambda *a, **k: cloud.records.run(run_id))
        work_run(
            cloud.records,
            cloud.inputs,
            cloud.scratch,
            run_id,
            evidence=cloud.evidence,
            month_limit_usd=LIMIT,
        )

    assert [found.run_id for found in cloud.evidence.read_every()] == [other]
    assert seeded[month_scope(month)] == 700


def test_an_attempt_that_is_still_running_has_its_held_funds_in_the_bucket(
    cloud: Backend,
    run_id: str,
    gateway: Serving,
    manifest: RunManifest,
    s3_endpoint: str,
) -> None:
    assert isinstance(cloud.evidence, S3Evidence)
    elsewhere = S3Evidence(cloud.evidence.bucket, s3_server.client_for(s3_endpoint))
    seen: list[tuple[str, int, int]] = []

    def look() -> None:
        (found,) = [item.data for item in elsewhere.read_all(run_id) if item.data]
        spend = prior_spend(elsewhere, run_id, ["api"], MONTH, lambda message: None)
        seen.append((found["detail"], found["held_nanos"], spend.month_nanos))

    _carry(cloud, run_id, gateway, manifest, cloud.evidence, look)

    ((detail, held, month),) = seen
    assert detail == PROVISIONAL_DETAIL
    assert held > 0
    assert month == held
    (final,) = [item.data for item in elsewhere.read_all(run_id) if item.data]
    assert final["detail"] != PROVISIONAL_DETAIL
    assert final["held_nanos"] == 0
    assert not final["log"].startswith("/")
