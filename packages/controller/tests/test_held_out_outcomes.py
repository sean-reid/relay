import shutil
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from check_support import definition, sh
from held_out_support import HELD_OUT

from relay_cli.source import write_bundle
from relay_controller import held_out
from relay_controller.checks import run_check
from relay_controller.verify import describe, scope_problems
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.tasks import CheckRecord
from repo_fixture import Repo

COMMIT = "c" * 40
HIDDEN = "checks/hidden.sh"


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    (path / "present.txt").write_text("here\n")
    return path


@pytest.fixture
def run_dir(tmp_path: Path) -> Path:
    path = tmp_path / "run"
    path.mkdir()
    return path


def copies_beside(tree: Path) -> list[Path]:
    return [
        path for path in tree.parent.iterdir() if path.is_dir() and path.name not in ("tree", "run")
    ]


def held(tmp_path: Path, script: str) -> dict[str, dict[str, Path]]:
    stored = tmp_path / "stored.sh"
    stored.write_text(script)
    return {"unit": {HIDDEN: stored}}


def check(
    tree: Path,
    run_dir: Path,
    files: dict[str, dict[str, Path]],
    candidate: CheckDefinition | None = None,
) -> CheckRecord:
    chosen = candidate or sh(f"sh {HIDDEN}", held_out="heldout")
    return run_check(chosen, tree, COMMIT, run_dir, "evidence", held_out=files)


def log(run_dir: Path) -> str:
    return (run_dir / "evidence" / "unit.log").read_text()


def safe(feedback: str) -> None:
    assert "relay-held-out" not in feedback
    assert HIDDEN not in feedback


def test_a_failed_check_gives_one_fixed_line_and_logs_the_exit(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    record = check(tree, run_dir, held(tmp_path, "echo $PWD; exit 3\n"))
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, 3)
    assert describe((record,)) == "held-out check unit failed"
    safe(describe((record,)))
    assert log(run_dir).startswith(str(tree.parent.resolve()))
    assert str(tree.resolve()) not in log(run_dir)
    assert log(run_dir).endswith("relay: exited with status 3\n")


@pytest.mark.parametrize("status", [137, 143])
def test_exit_137_and_143_are_failures_with_the_limited_form(
    tree: Path, run_dir: Path, tmp_path: Path, status: int
) -> None:
    record = check(tree, run_dir, held(tmp_path, f"exit {status}\n"))
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, status)
    assert describe((record,)) == "held-out check unit failed"
    assert log(run_dir) == f"relay: exited with status {status}\n"


def test_missing_required_outputs_give_the_fixed_failed_line(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    candidate = sh(f"sh {HIDDEN}", held_out="heldout", required_outputs=["out/result.txt"])
    record = check(tree, run_dir, held(tmp_path, "exit 0\n"), candidate)
    assert record.outcome is CheckOutcome.FAILED
    assert describe((record,)) == "held-out check unit failed"
    assert log(run_dir) == "relay: missing required outputs: out/result.txt\n"


def test_a_timeout_gives_the_fixed_timed_out_line(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    candidate = sh(f"sh {HIDDEN}", held_out="heldout", timeout_seconds=1)
    record = check(tree, run_dir, held(tmp_path, "sleep 30\n"), candidate)
    assert record.outcome is CheckOutcome.FAILED
    assert describe((record,)) == "held-out check unit timed out"
    assert log(run_dir) == "relay: timed out after 1 second\n"


def test_a_signal_gives_the_fixed_no_verdict_line(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    direct = definition("sh", HIDDEN, held_out="heldout")
    record = check(tree, run_dir, held(tmp_path, "kill -9 $$\n"), direct)
    assert record.outcome is CheckOutcome.FAILED
    assert describe((record,)) == "held-out check unit gave no verdict"
    assert log(run_dir) == "relay: killed by signal 9\n"


def test_a_program_that_cannot_start_gives_the_fixed_could_not_be_run_line(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    candidate = definition("no-such-program", "--flag", held_out="heldout")
    record = check(tree, run_dir, held(tmp_path, "exit 0\n"), candidate)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert describe((record,)) == "held-out check unit could not be run"
    assert "no-such-program" not in describe((record,))
    assert "could not start no-such-program" in log(run_dir)


def test_an_overlay_that_cannot_be_laid_gives_the_fixed_could_not_be_run_line(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    (tree / "checks").write_text("a file\n")
    record = check(tree, run_dir, held(tmp_path, "exit 0\n"))
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert describe((record,)) == "held-out check unit could not be run"
    assert "checks is not a plain directory" in log(run_dir)


def test_a_check_that_locks_a_directory_still_has_its_copy_removed(
    tree: Path, run_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[str] = []
    original = tempfile.mkdtemp

    def record_directory(*args: object, **kwargs: object) -> str:
        found = original(*args, **kwargs)  # type: ignore[call-overload]
        if kwargs.get("dir") is not None:
            made.append(found)
        return str(found)

    monkeypatch.setattr(tempfile, "mkdtemp", record_directory)
    script = "mkdir d && echo a > d/f && chmod 0500 d\n"
    record = check(tree, run_dir, held(tmp_path, script))
    assert record.outcome is CheckOutcome.PASSED
    assert len(made) == 1
    assert not Path(made[0]).exists()


def test_a_copy_that_cannot_be_removed_is_an_environment_error_with_the_reason_logged(
    tree: Path, run_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda *args, **kwargs: None)
    record = check(tree, run_dir, held(tmp_path, "exit 0\n"))
    monkeypatch.setattr(shutil, "rmtree", real)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert describe((record,)) == "held-out check unit could not be run"
    assert "the overlay copy could not be removed" in log(run_dir)
    for leftover in copies_beside(tree):
        shutil.rmtree(leftover, ignore_errors=True)


def test_feedback_reads_at_most_the_scanned_size_of_a_log(tmp_path: Path) -> None:
    big = tmp_path / "big.log"
    big.write_bytes(b"early\n" + b"x" * (3 << 20) + b"\nlate\n")
    assert len(held_out.read_scanned(big)) == held_out.MAX_SCANNED_BYTES


def test_matches_past_the_scanned_size_of_a_real_log_are_not_reported(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    script = "echo early; head -c 3000000 /dev/zero | tr '\\0' x; echo; echo late\n"
    failing = sh(
        f"sh {HIDDEN}",
        held_out="heldout",
        feedback_pattern="early|late",
        feedback_shows_output=True,
    )
    record = check(tree, run_dir, held(tmp_path, script + "exit 1\n"), failing)
    assert record.detail == "held-out check unit failed\nearly"


def test_a_long_match_is_cut_before_distinct_matches_are_counted() -> None:
    first, second = "a" * 200 + "b", "a" * 200 + "c"
    output = f"{first}\n{second}\n".encode()
    text = held_out.limited_feedback("unit", "a+[bc]", output, shows_output=True)
    assert text == "held-out check unit failed\n" + "a" * 200


@pytest.mark.parametrize(
    "writes",
    [
        {HIDDEN: "exit 0\n"},
        {"checks": "a file where the directory goes\n"},
        {"checks/hidden.sh/inner": "x\n"},
    ],
)
def test_a_scope_check_gives_one_fixed_line_for_a_landing_or_its_parents(
    tmp_path: Path, writes: dict[str, str]
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "--quiet")
    repo.write("src/api.txt", "nothing\n")
    base = repo.commit("base")
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    for name, text in writes.items():
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        (tree / name).write_text(text)
    candidate = workspace.commit_all(tree, "write where the hidden file lands")
    manifest = RunManifest.model_validate(load_yaml((HELD_OUT / "run.yaml").read_text()))
    task = manifest.tasks[0].model_copy(update={"writable_paths": ("**",)})
    problems = scope_problems(
        workspace, task, base, candidate, [], {"api-held-out": {HIDDEN: Path("unused")}}
    )
    assert problems == ["a path held out by check api-held-out may not be changed"]


def test_an_interrupt_during_a_check_is_not_replaced_when_the_copy_cannot_be_removed(
    tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    files = held(tmp_path, "exit 0\n")["unit"]
    real = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda *args, **kwargs: None)
    with pytest.raises(KeyboardInterrupt), held_out.laid_over(tree, files):
        raise KeyboardInterrupt
    monkeypatch.setattr(shutil, "rmtree", real)
    assert "relay: could not remove" in capsys.readouterr().err
    for leftover in copies_beside(tree):
        shutil.rmtree(leftover, ignore_errors=True)


def test_a_failed_check_without_held_out_files_spawns_no_matcher(
    tree: Path, run_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("a matcher process was started")

    monkeypatch.setattr(subprocess, "run", refuse)
    record = run_check(sh("echo no; exit 1"), tree, COMMIT, run_dir, "evidence")
    assert (record.outcome, record.detail) == (CheckOutcome.FAILED, "exited with status 1")


def test_source_conflicts_fold_case_and_see_a_gitlink(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    repo = Repo(root)
    repo.git("init", "--quiet")
    repo.write("Docs/Readme.md", "x\n")
    repo.git("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},vendor/lib")
    repo.git("add", "Docs")
    repo.git("commit", "--quiet", "--message", "with a gitlink")
    head = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", f"refs/relay/checkpoints/{head}", head)
    bundle = tmp_path / "source.bundle"
    write_bundle(root, head, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, head)
    paths = workspace.paths(head)
    assert "vendor/lib" in paths
    landed = {
        "unit": {
            "docs/README.md": Path("x"),
            "vendor/lib": Path("x"),
            "vendor/lib/t.py": Path("x"),
            "other/t.py": Path("x"),
        }
    }
    assert held_out.source_conflicts(landed, paths) == [
        "held-out check unit lands a file at docs/README.md, which the source has",
        "held-out check unit lands a file at vendor/lib, which the source has",
        "held-out check unit lands vendor/lib/t.py under a file the source has",
    ]


LEAK = "case-7: expected 9183"
PRINTS_HIDDEN = f"cat {HIDDEN}; exit 1"


def test_candidate_code_printing_the_hidden_file_shows_the_worker_nothing_of_it(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    files = held(tmp_path, f"echo '{LEAK}'\n")
    failing = sh(PRINTS_HIDDEN, held_out="heldout", feedback_pattern=r"case-\d+: expected \d+")
    record = check(tree, run_dir, files, failing)
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail == "held-out check unit failed"
    assert record.output is not None
    assert LEAK in (run_dir / record.output).read_text()


def test_the_opt_in_shows_the_matched_text_of_an_unknown_runner(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    files = held(tmp_path, f"echo '{LEAK}'\n")
    failing = sh(
        PRINTS_HIDDEN,
        held_out="heldout",
        feedback_pattern=r"case-\d+: expected \d+",
        feedback_shows_output=True,
    )
    record = check(tree, run_dir, files, failing)
    assert record.detail == f"held-out check unit failed\n{LEAK}"


def test_the_opt_in_does_not_replace_declared_names(
    tree: Path, run_dir: Path, tmp_path: Path
) -> None:
    stored = tmp_path / "test_hidden.py"
    stored.write_text("def test_reach():\n    assert False, 'expected 9183'\n")
    files = {"unit": {"checks/test_hidden.py": stored}}
    for shows in (False, True):
        failing = definition(
            "pytest",
            "-q",
            "checks/test_hidden.py",
            held_out="heldout",
            feedback_pattern=r"FAILED .*",
            feedback_shows_output=shows,
        )
        record = check(tree, run_dir, files, failing)
        assert record.detail.startswith("held-out check unit failed\nfailed: ")
        assert "test_reach" in record.detail
        assert "9183" not in record.detail


def test_a_failure_with_no_pattern_is_one_line_with_or_without_the_opt_in() -> None:
    assert held_out.limited_feedback("unit", None, b"x\n", shows_output=True) == (
        "held-out check unit failed"
    )
