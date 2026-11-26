import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from slice_support import (
    SLICE,
    Clock,
    Planting,
    Submit,
    init_repo,
    planting,
    scripted,
    states,
    submit_local_slice,
)

from relay_controller.candidate_scan import CandidateScan, parse_command
from relay_controller.local import carry
from relay_controller.main import main
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from relay_store.report import build, render
from repo_fixture import Repo

SCANNER = """#!/bin/sh
{{
  echo "== $#"
  for argument in "$@"; do echo "arg $argument"; done
  ls -A | sed 's/^/entry /'
  for file in "$@"; do echo "file $file"; cat "$file"; done
  echo "subject $(cat COMMIT_SUBJECT)"
  echo "home $(ls -A "$HOME" | wc -l | tr -d ' ')"
}} >> {record}
for file in "$@" COMMIT_SUBJECT; do
  if grep -q forbidden "$file"; then echo "found forbidden in $file"; exit 2; fi
done
"""


@pytest.fixture
def scanner(tmp_path: Path) -> tuple[Path, Path]:
    program = tmp_path / "bin" / "scanner"
    program.parent.mkdir()
    record = tmp_path / "record.txt"
    program.write_text(SCANNER.format(record=record))
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return program, record


def calls(record: Path) -> list[list[str]]:
    if not record.exists():
        return []
    blocks = record.read_text().split("== ")[1:]
    return [block.splitlines()[1:] for block in blocks]


def everywhere(run: dict[str, Any]) -> None:
    run["tasks"][0]["writable_paths"] = ["**"]


def plant_files(**files: str) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        for name, text in files.items():
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(text)
        (tree / "src" / "api.txt").write_text("reach\n")

    return plant


def api_attempts(store: LocalStore, run_id: str) -> tuple[Any, ...]:
    return store.attempts(run_id, "api")


def test_a_clean_candidate_passes_and_the_scanner_sees_only_added_lines(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    repo: Repo,
    scanner: tuple[Path, Path],
) -> None:
    program, record = scanner
    repo.write("src/multi.txt", "one\ntwo\n")
    repo.commit("add a file with two lines")
    run_id = submit_slice()

    def append(tree: Path) -> None:
        (tree / "src" / "multi.txt").write_text("one\ntwo\nthree\n")
        (tree / "src" / "api.txt").write_text("reach\n")

    run = carry(
        store, run_id, planting(api=append), clock, candidate_scan=CandidateScan((str(program),))
    )
    assert run.state is RunState.PUBLISHING
    first, *_ = calls(record)
    assert first == [
        "arg src/api.txt",
        "arg src/multi.txt",
        "entry COMMIT_SUBJECT",
        "entry src",
        "file src/api.txt",
        "reach",
        "file src/multi.txt",
        "three",
        "subject planted",
        "home 0",
    ]
    [attempt] = api_attempts(store, run_id)
    assert [(c.check_id, c.outcome) for c in attempt.checks] == [
        ("candidate-scan", CheckOutcome.PASSED),
        ("api-has-reach", CheckOutcome.PASSED),
    ]
    assert len(calls(record)) == 3


class Retrying(Planting):
    """Plants the marker on the first attempt and a clean edit after, keeping the feedback."""

    def __init__(self, workspace: Workspace) -> None:
        marker = plant_files(**{"src/notes.txt": "a forbidden word\n"})
        super().__init__(workspace.commit_all, {"api": marker})
        self.feedback: list[tuple[str, ...]] = []

    def work(self, assignment: Assignment) -> Any:
        if assignment.task.id == "api":
            self.feedback.append(assignment.feedback)
            if assignment.number > 1:
                self._plant["api"] = plant_files()
        return super().work(assignment)


def test_a_candidate_adding_the_marker_is_refused_and_the_feedback_carries_the_message(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice()
    workers: list[Retrying] = []

    def make(workspace: Workspace) -> Worker:
        workers.append(Retrying(workspace))
        return workers[0]

    run = carry(store, run_id, make, clock, candidate_scan=CandidateScan((str(program),)))
    assert run.state is RunState.PUBLISHING
    first, second = api_attempts(store, run_id)
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert [(c.check_id, c.outcome) for c in first.checks] == [
        ("candidate-scan", CheckOutcome.FAILED)
    ]
    assert first.checks[0].exit_status == 2
    assert "found forbidden in src/notes.txt" in first.detail
    assert workers[0].feedback[0] == ()
    assert "found forbidden in src/notes.txt" in workers[0].feedback[1][0]
    assert second.state is AttemptState.ACCEPTED
    assert "candidate-scan failed" in render(build(store, run_id))


def test_a_forbidden_commit_subject_is_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice()

    def make(workspace: Workspace) -> Worker:
        def commit(tree: Path, message: str) -> str:
            return workspace.commit_all(tree, "a forbidden subject")

        return Planting(commit, {"api": plant_files()})

    carry(store, run_id, make, clock, candidate_scan=CandidateScan((str(program),)))
    first, *_ = api_attempts(store, run_id)
    assert first.state is AttemptState.REJECTED
    assert "found forbidden in COMMIT_SUBJECT" in first.detail


def test_a_missing_scanner_is_an_environment_error_not_a_failed_candidate(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    run_id = submit_slice()
    run = carry(
        store,
        run_id,
        scripted(),
        clock,
        candidate_scan=CandidateScan((str(tmp_path / "absent"),)),
    )
    assert run.state is RunState.NEEDS_INPUT
    [attempt] = api_attempts(store, run_id)
    assert attempt.failure_category is FailureCategory.INFRASTRUCTURE
    assert [(c.check_id, c.outcome) for c in attempt.checks] == [
        ("candidate-scan", CheckOutcome.ENVIRONMENT_ERROR)
    ]
    assert "could not start" in attempt.detail
    assert states(store, run_id)["api"] is TaskState.BLOCKED


def test_paths_that_start_with_a_dash_are_not_read_as_options(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    repo: Repo,
    scanner: tuple[Path, Path],
) -> None:
    program, record = scanner
    run_id = submit_slice(manifest=everywhere)
    plant = plant_files(**{"-rf": "plain\n", "-dir/-x.txt": "nested\n", "ok.txt": "fine\n"})
    run = carry(
        store,
        run_id,
        planting(api=plant),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    assert run.state is RunState.PUBLISHING
    first, *_ = calls(record)
    assert first[:4] == ["arg ./-dir/-x.txt", "arg ./-rf", "arg ok.txt", "arg src/api.txt"]
    assert "file ./-rf" in first
    assert "plain" in first
    assert "nested" in first


def test_a_scanner_that_times_out_gives_no_verdict(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    program = tmp_path / "slow"
    program.write_text("#!/bin/sh\nsleep 30\n")
    program.chmod(0o755)
    run_id = submit_slice()
    started = time.monotonic()
    carry(
        store,
        run_id,
        scripted(),
        clock,
        candidate_scan=CandidateScan((str(program),), timeout_seconds=1),
    )
    assert time.monotonic() - started < 20
    first, *_ = api_attempts(store, run_id)
    assert [(c.check_id, c.outcome) for c in first.checks] == [
        ("candidate-scan", CheckOutcome.INCONCLUSIVE)
    ]
    assert first.failure_category is FailureCategory.INFRASTRUCTURE
    assert "timed out after 1 seconds" in first.detail


def test_a_scan_does_not_run_when_the_scope_checks_fail(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
) -> None:
    program, record = scanner
    run_id = submit_slice()
    carry(
        store,
        run_id,
        planting(api=plant_files(**{"elsewhere.txt": "x\n"})),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert "is outside the task's writable paths" in first.detail
    assert first.checks == ()
    assert len(calls(record)) == 1


def test_without_a_scan_the_record_holds_only_the_manifest_checks(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    carry(store, run_id, scripted(), clock)
    [attempt] = api_attempts(store, run_id)
    assert [c.check_id for c in attempt.checks] == ["api-has-reach"]


def test_the_command_is_split_like_a_shell_would_without_running_one() -> None:
    assert parse_command(None) is None
    assert parse_command("  ") is None
    scan = parse_command("tool --flag 'two words' $HOME; echo")
    assert scan is not None
    assert scan.command == ("tool", "--flag", "two words", "$HOME;", "echo")


def run_main(store: Path, run_id: str, *more: str) -> int:
    script = str(SLICE / "script.json")
    return main(["run", run_id, "--script", script, "--store", str(store), *more])


def test_the_controller_takes_the_scan_from_the_flag_or_the_environment(
    tmp_path: Path,
    repo: Repo,
    scanner: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program, record = scanner
    monkeypatch.delenv("RELAY_CANDIDATE_SCAN", raising=False)
    store = LocalStore(tmp_path / "flag-store")
    run_id = submit_local_slice(repo, store)
    assert run_main(store.root, run_id, "--candidate-scan", str(program)) == 0
    assert len(calls(record)) == 3
    record.unlink()
    other = init_repo(tmp_path / "other-project")
    env_store = LocalStore(tmp_path / "env-store")
    env_id = submit_local_slice(other, env_store)
    monkeypatch.setenv("RELAY_CANDIDATE_SCAN", str(program))
    assert run_main(env_store.root, env_id) == 0
    assert len(calls(record)) == 3


def test_an_unbalanced_quote_in_the_command_is_an_error(
    tmp_path: Path, repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    store = LocalStore(tmp_path / "store")
    run_id = submit_local_slice(repo, store)
    assert run_main(store.root, run_id, "--candidate-scan", "tool 'open") == 2
    assert "quotation" in capsys.readouterr().err
    assert store.run(run_id).state is RunState.QUEUED
