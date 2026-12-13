"""A rejected attempt's commit survives the loss of the controller's workspace, on each backend."""

import shutil
import subprocess
from pathlib import Path

import pytest
from slice_support import Clock, altered, scripted, submit_slice_to, write

from relay_controller.bundling import keep_check_logs
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.results import ResultStatus
from relay_domain.states import AttemptState, RunState
from relay_domain.tasks import CheckRecord
from relay_store.backend import Backend, file_backend
from relay_store.bundles import MAX_LOG_BYTES, S3Bundles, attempt_bundle_name
from repo_fixture import Repo

WRONG = "nothing to see here\n"
RUN = "11111111-2222-4333-8444-555555555555"


@pytest.fixture(params=["file", "cloud"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    if request.param == "file":
        return file_backend(tmp_path / "store")
    chosen: Backend = request.getfixturevalue("cloud")
    return chosen


def carry_run(backend: Backend, run_id: str, clock: Clock, script: Script) -> None:
    carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        scripted(script),
        clock,
        evidence=backend.evidence,
        bundles=backend.bundles,
    )


def show(repo: Path, commit: str, path: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "show", f"{commit}:{path}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_the_commit_of_an_attempt_the_checks_refused_is_kept_and_restored(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", "reach\n")))
    carry_run(backend, run_id, clock, script)
    run = backend.records.run(run_id)
    assert run.state is RunState.PUBLISHING

    refused, accepted = backend.records.attempts(run_id, "api")
    assert refused.state is AttemptState.REJECTED
    assert refused.bundle is not None
    assert refused.bundle.name == attempt_bundle_name("api-1")
    assert accepted.bundle is None
    assert refused.result is not None
    assert refused.result.candidate_commit is not None
    commit = refused.result.candidate_commit

    shutil.rmtree(backend.scratch.workspace(run_id))
    rebuilt = Workspace(backend.scratch.workspace(run_id), run.submitted_at)
    rebuilt.import_bundle(
        backend.inputs.input_file(run.input_revision, "source.bundle"), run.source_commit
    )
    assert not rebuilt.has_commit(commit)
    target = backend.scratch.root / "fetched.bundle"
    assert backend.bundles.fetch(run_id, refused.bundle, target)
    rebuilt.import_bundle(target, commit)
    assert show(rebuilt.repo, commit, "src/api.txt") == WRONG


def test_a_bundle_that_cannot_be_written_leaves_the_attempt_rejected_with_none_recorded(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    bundles = backend.bundles
    if isinstance(bundles, S3Bundles):
        bundles = S3Bundles("no-such-bucket", bundles.client)
    else:
        (backend.scratch.run_directory(run_id) / "bundles").write_text("in the way")
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", "reach\n")))
    carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        scripted(script),
        clock,
        evidence=backend.evidence,
        bundles=bundles,
    )
    refused, _ = backend.records.attempts(run_id, "api")
    assert refused.state is AttemptState.REJECTED
    assert refused.bundle is None
    assert "no bundle of attempt api-1 was kept" in capsys.readouterr().err


def test_an_attempt_that_gave_no_candidate_has_no_bundle(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    gave_up = Step(status=ResultStatus.FAILED, summary="could not")
    carry_run(backend, run_id, clock, altered(api=(gave_up, write("src/api.txt", "reach\n"))))
    refused, _ = backend.records.attempts(run_id, "api")
    assert refused.state is AttemptState.REJECTED
    assert refused.bundle is None


def test_the_log_of_each_check_of_a_rejected_attempt_is_kept(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", "reach\n")))
    carry_run(backend, run_id, clock, script)
    refused, accepted = backend.records.attempts(run_id, "api")
    for attempt in (refused, accepted):
        for record in attempt.checks:
            expected = (backend.scratch.run_directory(run_id) / (record.output or "")).read_bytes()
            assert (
                backend.bundles.fetch_log(run_id, attempt.attempt_id, record.check_id) == expected
            )


def test_a_bundle_over_the_cap_is_not_kept_and_says_so(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("relay_controller.bundling.MAX_ATTEMPT_BUNDLE_BYTES", 1)
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    script = altered(api=(write("src/api.txt", WRONG), write("src/api.txt", "reach\n")))
    carry_run(backend, run_id, clock, script)
    refused, _ = backend.records.attempts(run_id, "api")
    assert refused.state is AttemptState.REJECTED
    assert refused.bundle is None
    assert "the cap is 1" in capsys.readouterr().err


def test_a_log_over_the_cap_keeps_its_tail_behind_a_note(tmp_path: Path) -> None:
    store = file_backend(tmp_path / "store")
    log = tmp_path / "run" / "unit.log"
    log.parent.mkdir()
    body = b"".join(f"line {number}\n".encode() for number in range(200_000))
    log.write_bytes(body)
    record = CheckRecord(
        check_id="unit",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.FAILED,
        commit="a" * 40,
        output="unit.log",
    )
    keep_check_logs(store.bundles, RUN, "api-1", [record], log.parent, set())
    kept = store.bundles.fetch_log(RUN, "api-1", "unit")
    assert kept is not None
    assert len(kept) <= MAX_LOG_BYTES
    assert kept.startswith(b"relay: the first ")
    assert kept.endswith(body[-1000:])


def test_a_held_out_check_has_no_log_kept(tmp_path: Path) -> None:
    store = file_backend(tmp_path / "store")
    log = tmp_path / "run" / "hidden.log"
    log.parent.mkdir()
    log.write_bytes(b"the secret\n")
    record = CheckRecord(
        check_id="hidden",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.FAILED,
        commit="a" * 40,
        output="hidden.log",
    )
    keep_check_logs(store.bundles, RUN, "api-1", [record], log.parent, {"hidden"})
    assert store.bundles.fetch_log(RUN, "api-1", "hidden") is None
