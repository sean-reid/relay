import stat
import time
from collections.abc import Callable
from datetime import UTC, datetime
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

from bundle_fixture import built, seam
from relay_controller.candidate_scan import CandidateScan, parse_command
from relay_controller.local import carry
from relay_controller.main import main
from relay_controller.worker import Assignment, Feedback, Worker
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.gitio import git
from relay_store.local import LocalStore
from relay_store.report import render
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
        *seam(store),
        run_id,
        planting(api=append),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    assert run.state is RunState.PUBLISHING
    first, *_ = calls(record)
    assert first == [
        "arg COMMIT_SUBJECT",
        "arg src/api.txt",
        "arg src/multi.txt",
        "entry COMMIT_SUBJECT",
        "entry src",
        "file COMMIT_SUBJECT",
        "planted",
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
        self.feedback: list[tuple[Feedback, ...]] = []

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

    run = carry(*seam(store), run_id, make, clock, candidate_scan=CandidateScan((str(program),)))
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
    assert "found forbidden in src/notes.txt" in "\n".join(workers[0].feedback[1][0].lines)
    assert second.state is AttemptState.ACCEPTED
    assert "candidate-scan failed" in render(built(store, run_id))


def test_a_forbidden_commit_subject_is_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice()

    def make(workspace: Workspace) -> Worker:
        def commit(tree: Path, message: str) -> str:
            return workspace.commit_all(tree, "a forbidden subject")

        return Planting(commit, {"api": plant_files()})

    carry(*seam(store), run_id, make, clock, candidate_scan=CandidateScan((str(program),)))
    first, *_ = api_attempts(store, run_id)
    assert first.state is AttemptState.REJECTED
    assert "found forbidden in COMMIT_SUBJECT" in first.detail


def test_a_missing_scanner_is_an_environment_error_not_a_failed_candidate(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    run_id = submit_slice()
    run = carry(
        *seam(store),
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


def test_a_scan_killed_by_a_signal_is_not_blamed_on_the_candidate(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    program = tmp_path / "scan"
    program.write_text("#!/bin/sh\nkill -KILL $$\n")
    program.chmod(0o755)
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(), clock, candidate_scan=CandidateScan((str(program),)))
    [first, *_] = api_attempts(store, run_id)
    assert [(c.check_id, c.outcome) for c in first.checks] == [
        ("candidate-scan", CheckOutcome.INCONCLUSIVE)
    ]
    assert first.failure_category is FailureCategory.INFRASTRUCTURE


def test_a_scan_command_that_cannot_start_is_not_blamed_on_the_candidate(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    scan = CandidateScan(("./no-such-scan",))
    run = carry(*seam(store), run_id, scripted(), clock, candidate_scan=scan)
    assert run.state is RunState.NEEDS_INPUT
    [first] = api_attempts(store, run_id)
    assert [(c.check_id, c.outcome) for c in first.checks] == [
        ("candidate-scan", CheckOutcome.ENVIRONMENT_ERROR)
    ]
    assert first.failure_category is FailureCategory.INFRASTRUCTURE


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
        *seam(store),
        run_id,
        planting(api=plant),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    assert run.state is RunState.PUBLISHING
    first, *_ = calls(record)
    assert first[:5] == [
        "arg COMMIT_SUBJECT",
        "arg ./-dir/-x.txt",
        "arg ./-rf",
        "arg ok.txt",
        "arg src/api.txt",
    ]
    assert "file ./-rf" in first
    assert "plain" in first
    assert "nested" in first


class Recorder(Planting):
    """Plays the planted edit every attempt and keeps the feedback each attempt was given."""

    def __init__(self, workspace: Workspace, plant: Callable[[Path], None]) -> None:
        super().__init__(workspace.commit_all, {"api": plant})
        self.feedback: list[tuple[Feedback, ...]] = []

    def work(self, assignment: Assignment) -> Any:
        if assignment.task.id == "api":
            self.feedback.append(assignment.feedback)
        return super().work(assignment)


def test_a_scanner_that_times_out_fails_the_candidate_and_uses_an_attempt(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    program = tmp_path / "slow"
    program.write_text("#!/bin/sh\nsleep 30\n")
    program.chmod(0o755)
    run_id = submit_slice()
    workers: list[Recorder] = []

    def make(workspace: Workspace) -> Worker:
        workers.append(Recorder(workspace, plant_files()))
        return workers[0]

    started = time.monotonic()
    carry(
        *seam(store),
        run_id,
        make,
        clock,
        candidate_scan=CandidateScan((str(program),), timeout_seconds=1),
    )
    assert time.monotonic() - started < 30
    first, second = api_attempts(store, run_id)
    assert [(c.check_id, c.outcome) for c in first.checks] == [
        ("candidate-scan", CheckOutcome.FAILED)
    ]
    assert first.failure_category is FailureCategory.SEMANTIC
    assert "the scan timed out on this candidate" in first.detail
    assert "the scan timed out on this candidate" in "\n".join(workers[0].feedback[1][0].lines)
    assert second.failure_category is FailureCategory.SEMANTIC
    [task] = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (2, 0)


def test_a_scan_does_not_run_when_the_scope_checks_fail(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
) -> None:
    program, record = scanner
    run_id = submit_slice()
    carry(
        *seam(store),
        run_id,
        planting(api=plant_files(**{"elsewhere.txt": "x\n"})),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert "is outside the task's writable paths" in first.detail
    assert first.checks == ()
    scanned = [argument for call in calls(record) for argument in call]
    assert "arg elsewhere.txt" not in scanned
    assert "arg src/api.txt" not in scanned
    assert "arg cli/main.txt" in scanned


def blobs(paths: dict[str, str]) -> Callable[[Workspace], Worker]:
    """A worker whose commit holds `paths` exactly as git names them, whatever the filesystem."""

    def make(workspace: Workspace) -> Worker:
        def commit(tree: Path, message: str) -> str:
            workspace._git(tree, "add", "src/api.txt")
            for path, text in paths.items() if message == "planted" else ():
                sha = git(tree, "hash-object", "-w", "--stdin", stdin=text.encode()).stdout
                entry = f"100644,{sha.decode().strip()},{path}"
                git(
                    tree,
                    *("-c", "core.precomposeunicode=false", "update-index", "--add"),
                    *("--cacheinfo", entry),
                    env=workspace._env,
                )
            workspace._git(tree, "commit", "--quiet", "--message", message)
            return workspace._text(tree, "rev-parse", "HEAD")

        return Planting(commit, {"api": plant_files()})

    return make


@pytest.mark.parametrize(
    ("paths", "message"),
    [
        (
            ["src/Bad.txt", "src/bad.txt"],
            "src/Bad.txt and src/bad.txt would be the same file in the scan",
        ),
        (
            ["src/caf\u00e9.txt", "src/cafe\u0301.txt"],
            "would be the same file in the scan",
        ),
        (
            ["commit_subject/x"],
            "commit_subject/x collides with COMMIT_SUBJECT, the file holding the commit subject",
        ),
        (
            ["src/Dir", "src/dir/file.txt"],
            "would be a file and a directory in the scan",
        ),
    ],
)
def test_paths_that_would_share_a_place_in_the_scan_are_refused_unscanned(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
    paths: list[str],
    message: str,
) -> None:
    program, record = scanner
    run_id = submit_slice(manifest=everywhere)
    carry(
        *seam(store),
        run_id,
        blobs(dict.fromkeys(paths, "forbidden\n")),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.state is AttemptState.REJECTED
    assert first.failure_category is FailureCategory.SEMANTIC
    assert [(c.check_id, c.outcome) for c in first.checks] == [
        ("candidate-scan", CheckOutcome.FAILED)
    ]
    assert message in first.detail
    scanned = [argument for call in calls(record) for argument in call]
    assert not any(path in argument for path in paths for argument in scanned)


@pytest.mark.parametrize(
    ("limits", "files"),
    [
        ({"max_files": 1}, {"src/a.txt": "one\n", "src/b.txt": "two\n"}),
        ({"max_bytes": 20}, {"src/big.txt": "x" * 100 + "\n"}),
    ],
)
def test_a_change_past_the_caps_is_refused_with_the_reason(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
    limits: dict[str, int],
    files: dict[str, str],
) -> None:
    program, record = scanner
    run_id = submit_slice()
    carry(
        *seam(store),
        run_id,
        planting(api=plant_files(**files)),
        clock,
        candidate_scan=CandidateScan((str(program),), **limits),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.failure_category is FailureCategory.SEMANTIC
    assert "too large to scan; make a smaller one" in first.detail
    scanned = [argument for call in calls(record) for argument in call]
    assert not any("src/a.txt" in argument or "src/big.txt" in argument for argument in scanned)


def test_a_candidate_that_only_deletes_still_gives_the_scanner_the_subject(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    repo: Repo,
    scanner: tuple[Path, Path],
) -> None:
    program, record = scanner
    repo.write("src/old.txt", "old\n")
    repo.commit("add a file to delete")
    run_id = submit_slice()

    def delete(tree: Path) -> None:
        (tree / "src" / "old.txt").unlink()

    carry(
        *seam(store),
        run_id,
        planting(api=delete),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = calls(record)
    assert first == [
        "arg COMMIT_SUBJECT",
        "entry COMMIT_SUBJECT",
        "file COMMIT_SUBJECT",
        "planted",
        "subject planted",
        "home 0",
    ]


def test_control_characters_in_the_scanner_output_do_not_reach_the_feedback(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    program = tmp_path / "noisy"
    program.write_text("#!/bin/sh\nprintf '\\033[31mfound\\033[0m\\007 bad\\tnews\\n'\nexit 2\n")
    program.chmod(0o755)
    run_id = submit_slice()
    carry(
        *seam(store),
        run_id,
        scripted(),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.detail.endswith("found bad\tnews)")
    assert "\x1b" not in first.detail
    assert "\x07" not in first.detail


def test_without_a_scan_the_record_holds_only_the_manifest_checks(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(), clock)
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
    run_id = submit_local_slice(repo, store, at=datetime.now(UTC))
    assert run_main(store.root, run_id, "--candidate-scan", str(program)) == 0
    assert len(calls(record)) == 3
    record.unlink()
    other = init_repo(tmp_path / "other-project")
    env_store = LocalStore(tmp_path / "env-store")
    env_id = submit_local_slice(other, env_store, at=datetime.now(UTC))
    monkeypatch.setenv("RELAY_CANDIDATE_SCAN", str(program))
    assert run_main(env_store.root, env_id) == 0
    assert len(calls(record)) == 3


def test_an_unbalanced_quote_in_the_command_is_an_error(
    tmp_path: Path, repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    store = LocalStore(tmp_path / "store")
    run_id = submit_local_slice(repo, store, at=datetime.now(UTC))
    assert run_main(store.root, run_id, "--candidate-scan", "tool 'open") == 2
    assert "quotation" in capsys.readouterr().err
    assert store.run(run_id).state is RunState.QUEUED


def test_a_text_file_with_a_nul_byte_is_still_scanned(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice()

    def plant(tree: Path) -> None:
        (tree / "src" / "api.txt").write_bytes(b"\0\0 forbidden\n")

    carry(
        *seam(store),
        run_id,
        planting(api=plant),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert "found forbidden in src/api.txt" in first.detail


def test_added_lines_that_look_like_diff_syntax_reach_the_scanner_under_their_own_file(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
) -> None:
    program, record = scanner
    run_id = submit_slice(manifest=everywhere)
    plant = plant_files(
        **{
            "src/one": "+++ b/src/two\n",
            "src/two": "diff --git a/src/one b/src/one\n",
            "src/three": "@@ -1 +1 @@\nno newline at the end",
        }
    )
    run = carry(
        *seam(store),
        run_id,
        planting(api=plant),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    assert run.state is RunState.PUBLISHING
    first, *_ = calls(record)
    assert "file src/one" in first
    assert first[first.index("file src/one") + 1] == "+++ b/src/two"
    assert first[first.index("file src/two") + 1] == "diff --git a/src/one b/src/one"
    at = first.index("file src/three")
    assert first[at + 1 : at + 3] == ["@@ -1 +1 @@", "no newline at the end"]


def test_a_symlink_replaced_by_a_file_is_scanned_as_the_file(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    repo: Repo,
    scanner: tuple[Path, Path],
) -> None:
    program, _ = scanner
    (repo.root / "src" / "link").symlink_to("api.txt")
    repo.commit("add a link")
    run_id = submit_slice()

    def plant(tree: Path) -> None:
        (tree / "src" / "link").unlink()
        (tree / "src" / "link").write_text("forbidden\n")
        (tree / "src" / "api.txt").write_text("reach\n")

    carry(
        *seam(store),
        run_id,
        planting(api=plant),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.detail.endswith("found forbidden in src/link)")


def test_a_file_replaced_by_a_symlink_is_refused_before_the_scan(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
) -> None:
    program, _ = scanner
    run_id = submit_slice()

    def plant(tree: Path) -> None:
        (tree / "src" / "api.txt").unlink()
        (tree / "src" / "api.txt").symlink_to("../README.md")

    carry(
        *seam(store),
        run_id,
        planting(api=plant),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.detail == "src/api.txt is a symlink, not a regular file"
    assert first.checks == ()


def test_paths_in_a_refusal_are_printable_ascii_and_the_record_serialises(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice(manifest=everywhere)
    odd = "src/A\x1b[31m\nb\u202e"
    carry(
        *seam(store),
        run_id,
        blobs({odd: "x\n", odd.lower(): "y\n"}),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert "would be the same file in the scan" in first.detail
    assert first.detail.isascii()
    assert "\x1b" not in first.detail
    assert "\n" not in first.detail
    assert "\\x1b[31m\\nb\\u202e" in first.detail
    assert first.model_dump_json()


def test_a_name_the_filesystem_cannot_hold_is_a_printable_refusal(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    program = tmp_path / "ok"
    program.write_text("#!/bin/sh\nexit 0\n")
    program.chmod(0o755)
    run_id = submit_slice(manifest=everywhere)
    carry(
        *seam(store),
        run_id,
        blobs({"src/" + "x" * 300 + "\x1b": "x\n"}),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.detail.isascii()
    assert "cannot be laid out for the scan: File name too long" in first.detail
    assert first.model_dump_json()


def test_too_many_bytes_of_path_names_is_too_large_to_scan(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, record = scanner
    run_id = submit_slice()
    carry(
        *seam(store),
        run_id,
        planting(api=plant_files(**{"src/a-long-enough-name.txt": "x\n"})),
        clock,
        candidate_scan=CandidateScan((str(program),), max_argv_bytes=20),
    )
    first, *_ = api_attempts(store, run_id)
    assert "too large to scan; make a smaller one" in first.detail
    assert "bytes of added and removed text together" in first.detail
    assert not any("a-long-enough-name" in line for call in calls(record) for line in call)


def test_a_git_failure_in_the_diff_stream_refuses_the_candidate_and_spends_an_attempt(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    scanner: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    program, _ = scanner
    original = Workspace._stream

    def failing(self: Workspace, args: tuple[str, ...], limit: int, timeout: float) -> bytes:
        return original(self, ("rev-parse", "--verify", "absent"), limit, timeout)

    monkeypatch.setattr(Workspace, "_stream", failing)
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(), clock, candidate_scan=CandidateScan((str(program),)))
    first, *_ = api_attempts(store, run_id)
    assert first.failure_category is FailureCategory.SEMANTIC
    assert first.detail.startswith("git could not process the candidate: git rev-parse failed")
    [task] = [t for t in store.tasks(run_id) if t.task_id == "api"]
    assert (task.semantic_attempts, task.infrastructure_retries) == (2, 0)


def test_invisible_formatting_characters_are_dropped_from_the_feedback(
    store: LocalStore, submit_slice: Submit, clock: Clock, tmp_path: Path
) -> None:
    program = tmp_path / "bidi"
    program.write_text(
        "#!/bin/sh\nprintf 'a\\342\\200\\256b\\342\\200\\213c\\342\\200\\250d\\n'\nexit 2\n"
    )
    program.chmod(0o755)
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(), clock, candidate_scan=CandidateScan((str(program),)))
    first, *_ = api_attempts(store, run_id)
    assert first.detail.endswith("abcd)")


def test_a_name_that_is_not_utf8_collides_and_is_reported_in_ascii(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice(manifest=everywhere)
    carry(
        *seam(store),
        run_id,
        blobs({"src/\udcffA": "x\n", "src/\udcffa": "y\n"}),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.detail == (
        "candidate-scan failed (src/\\udcffA and src/\\udcffa would be the same file in the scan)"
    )
    assert first.model_dump_json()


def test_a_scope_refusal_names_a_non_utf8_path_in_ascii(
    store: LocalStore, submit_slice: Submit, clock: Clock, scanner: tuple[Path, Path]
) -> None:
    program, _ = scanner
    run_id = submit_slice()
    carry(
        *seam(store),
        run_id,
        blobs({"other/\udcff\x1b": "x\n"}),
        clock,
        candidate_scan=CandidateScan((str(program),)),
    )
    first, *_ = api_attempts(store, run_id)
    assert first.detail == "other/\\udcff\\x1b is outside the task's writable paths"
