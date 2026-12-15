"""A scripted run carried from submit to publishing on each backend, with a real git workspace."""

import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from pull_support import Sandboxed
from slice_support import GOOD, SLICE, Clock, scripted, submit_slice_to

from relay_controller.local import carry
from relay_controller.main import main
from relay_domain.acceptance import CheckOutcome
from relay_domain.breaker import BreakerReport, Finding, ReportedProbe
from relay_domain.states import AttemptState, RunState, TaskState
from relay_domain.summary import RunSummary
from relay_store import dynamo_summary, report
from relay_store.backend import Backend, file_backend
from relay_store.dynamo import DynamoRecords
from relay_store.errors import UnknownRunError
from relay_store.records import resolve
from repo_fixture import Repo


@pytest.fixture(params=["file", "cloud"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    if request.param == "file":
        return file_backend(tmp_path / "store")
    chosen: Backend = request.getfixturevalue("cloud")
    return chosen


def show(backend: Backend, run_id: str, spec: str) -> str:
    repo = backend.scratch.workspace(run_id) / "repo.git"
    done = subprocess.run(
        ["git", "-C", str(repo), "show", spec], capture_output=True, text=True, check=True
    )
    return done.stdout


def test_a_run_is_carried_from_submit_to_publishing(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    assert backend.records.run(run_id).state is RunState.QUEUED

    run = carry(backend.records, backend.inputs, backend.scratch, run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    assert backend.records.run(run_id) == run
    tasks = backend.records.tasks(run_id)
    assert {task.state for task in tasks} == {TaskState.ACCEPTED}

    candidate = backend.records.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == ["api", "cli", "guide"]
    assert [check.outcome for check in candidate.checks] == [CheckOutcome.PASSED] * 3
    assert "reach(start)" in show(backend, run_id, f"{candidate.head}:src/api.txt")
    assert "# Guide" in show(backend, run_id, f"{candidate.head}:docs/guide.md")

    (guide,) = backend.records.attempts(run_id, "guide")
    assert guide.state is AttemptState.ACCEPTED
    assert guide.checks[0].output is not None
    assert (backend.scratch.run_directory(run_id) / guide.checks[0].output).is_file()
    assert (backend.scratch.workspace(run_id) / "repo.git").is_dir()

    states = [e.new_state for e in backend.records.events(run_id) if e.entity.value == "run"]
    assert states == ["queued", "running", "verifying", "publishing"]
    assert [item.run_id for item in backend.records.runs().runs] == [run_id]
    assert resolve(backend.records, run_id[:8]) == run_id


def test_carrying_a_publishing_run_again_changes_nothing(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    first = carry(backend.records, backend.inputs, backend.scratch, run_id, scripted(), clock)
    events = backend.records.events(run_id)
    assert (
        carry(backend.records, backend.inputs, backend.scratch, run_id, scripted(), clock) == first
    )
    assert backend.records.events(run_id) == events


def test_a_run_that_does_not_exist_is_refused_without_leaving_a_directory(
    backend: Backend, clock: Clock
) -> None:
    run_id = "11111111-2222-4333-8444-555555555555"
    with pytest.raises(UnknownRunError):
        carry(backend.records, backend.inputs, backend.scratch, run_id, scripted(), clock)
    assert not backend.scratch.run_directory(run_id).exists()


def test_the_controller_names_the_cloud_variable_that_is_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RELAY_STORE", raising=False)
    monkeypatch.delenv("RELAY_INPUTS_BUCKET", raising=False)
    monkeypatch.setenv("RELAY_TABLE_NAME", "table")
    assert main(["run", "deadbeef", "--script", str(SLICE / "script.json")]) == 2
    assert "RELAY_INPUTS_BUCKET is not set" in capsys.readouterr().err


def test_a_failing_table_save_prints_no_table_name_and_does_not_fail_the_run(
    cloud: Backend,
    repo: Repo,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert isinstance(cloud.records, DynamoRecords)

    def save(self: DynamoRecords, summary: RunSummary) -> None:
        dynamo_summary.save(
            self.client, "no-such-table-relay-secret", summary, time.monotonic() + 5
        )

    monkeypatch.setattr(DynamoRecords, "save_summary", save)
    run_id = submit_slice_to(repo, cloud.records, cloud.inputs)
    run = carry(
        cloud.records,
        cloud.inputs,
        cloud.scratch,
        run_id,
        scripted(),
        clock,
        evidence=cloud.evidence,
    )
    assert run.state is RunState.PUBLISHING
    printed = capsys.readouterr().err
    assert "the summary was not saved (StoreError)" in printed
    assert "secret" not in printed
    assert "no-such-table" not in printed
    monkeypatch.undo()
    assert cloud.records.summaries([run_id]) == {}


def test_the_breaker_step_keeps_its_record_and_the_report_shows_it_on_each_backend(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    def breaking(run: dict[str, Any]) -> None:
        run["schema_version"] = "1.4"
        run["budget"]["breaker_model_usd"] = "0.40"

    claim = ReportedProbe(
        command="grep -q nothing-of-the-kind src/api.txt || { echo 'sink state missing'; exit 1; }",
        exit_status=1,
        expected_line="sink state missing",
        finding=Finding.BROKE,
    )
    script = GOOD.model_copy(update={"breaker": BreakerReport(probes=(claim,))})
    run_id = submit_slice_to(repo, backend.records, backend.inputs, breaking)
    assert backend.records.breaker(run_id) is None

    run = carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        scripted(script),
        clock,
        runner=Sandboxed(),
    )

    assert run.state is RunState.PUBLISHING
    found = backend.records.breaker(run_id)
    candidate = backend.records.candidate(run_id)
    assert found is not None
    assert candidate is not None
    assert (found.candidate, found.ended) == (candidate.head, "finished")
    assert [(p.command, p.reproduced) for p in found.probes] == [(claim.command, True)]
    data = report.build(backend.records, backend.inputs, backend.evidence, run_id)
    assert data["breaker"] == found.model_dump(mode="json")
    assert "broke (failed again when run a second time, exit 1)" in report.render(data)
