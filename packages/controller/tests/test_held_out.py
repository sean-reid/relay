import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from check_support import sh
from held_out_support import HELD_OUT, HIDDEN, SECRET, Watching, submit_held_out
from slice_support import states

from bundle_fixture import seam
from relay_controller import held_out
from relay_controller.checks import run_check
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.verify import held_out_problems
from relay_controller.worker import Feedback
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.identifiers import globs_overlap
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

COMMIT = "c" * 40
LIMITED = "held-out check api-held-out failed\nno test name could be read"


def watching(workspace: Workspace) -> Watching:
    return Watching(workspace.commit_all)


def test_a_candidate_failing_only_the_held_out_check_is_retried_with_the_limited_feedback(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    spy: list[Watching] = []

    def make(workspace: Workspace) -> Watching:
        spy.append(watching(workspace))
        return spy[0]

    run = carry(*seam(store), run_id, make, clock, scripted=True)
    assert run.state is RunState.PUBLISHING
    first, second = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.detail == LIMITED
    assert [(c.check_id, c.outcome, c.held_out) for c in first.checks] == [
        ("api-has-reach", CheckOutcome.PASSED, False),
        ("api-held-out", CheckOutcome.FAILED, True),
        ("api-no-overlay", CheckOutcome.PASSED, False),
    ]
    assert second.state is AttemptState.ACCEPTED
    assert [a.feedback for a in spy[0].assignments] == [
        (),
        (Feedback(attempt=1, check_id="api-held-out", lines=tuple(LIMITED.splitlines())),),
    ]
    sent = "".join(line for entry in spy[0].assignments[1].feedback for line in entry.lines)
    assert SECRET not in sent
    assert "src/api.txt names" not in sent


def _feedback_of_second_attempt(
    store: LocalStore,
    repo: Repo,
    clock: Callable[[], datetime],
    change: Callable[[dict[str, dict[str, object]]], None],
) -> tuple[Feedback, ...]:
    def acceptance(checks: Any) -> None:
        change({check["id"]: check for check in checks["checks"]})

    run_id = submit_held_out(repo, store, acceptance)
    spy: list[Watching] = []

    def make(workspace: Workspace) -> Watching:
        spy.append(watching(workspace))
        return spy[0]

    carry(*seam(store), run_id, make, clock, scripted=True)
    return spy[0].assignments[1].feedback


def test_a_candidate_printing_the_held_out_file_shows_the_next_attempt_none_of_it(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    def prints(checks: dict[str, dict[str, object]]) -> None:
        held = checks["api-held-out"]
        held["argv"] = ["sh", "-c", "cat checks/hidden.sh; sh checks/hidden.sh"]
        held["feedback_shows_output"] = True

    feedback = _feedback_of_second_attempt(store, repo, clock, prints)
    held_entry = next(entry for entry in feedback if entry.check_id == "api-held-out")
    assert held_entry.lines == tuple(LIMITED.splitlines())
    sent = "\n".join(line for entry in feedback for line in entry.lines)
    for line in (HELD_OUT / HIDDEN).read_text().splitlines():
        assert len(line.strip()) < 6 or line.strip() not in sent
    assert "hidden answer" not in sent
    assert "case-" not in sent


def test_a_visible_check_gives_its_feedback_line_as_before(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    def prints(checks: dict[str, dict[str, object]]) -> None:
        checks["api-has-reach"]["argv"] = ["sh", "-c", "echo case-1: expected 1 got 0; exit 1"]

    feedback = _feedback_of_second_attempt(store, repo, clock, prints)
    visible = next(entry for entry in feedback if entry.check_id == "api-has-reach")
    assert visible.lines == ("exited with status 1",)


def test_the_worker_is_not_told_a_protected_path_that_could_name_a_held_out_landing(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    def protect(checks: Any) -> None:
        by_id = {check["id"]: check for check in checks["checks"]}
        by_id["api-has-reach"]["protected_paths"] = ["**/conftest.py", "**/*.sh", "checks/h*"]
        by_id["api-held-out"]["protected_paths"] = ["src/pinned/**"]

    run_id = submit_held_out(repo, store, protect)
    spy: list[Watching] = []

    def make(workspace: Workspace) -> Watching:
        spy.append(watching(workspace))
        return spy[0]

    carry(*seam(store), run_id, make, clock, scripted=True)
    task = spy[0].assignments[0].task
    assert globs_overlap("src/pinned/**", task.writable_paths[0])
    assert globs_overlap("checks/h*", "checks/hidden.sh")
    assert spy[0].assignments[0].protected == ("**/conftest.py",)


def test_the_owner_keeps_the_full_output_of_a_held_out_check(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    carry(*seam(store), run_id, watching, clock, scripted=True)
    first, _ = store.attempts(run_id, "api")
    output = first.checks[1].output
    assert output is not None
    log = (store.scratch.run_directory(run_id) / output).read_text()
    assert SECRET in log
    assert first.checks[1].output_sha256 is not None


def test_the_worker_is_never_given_a_held_out_file(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    spy: list[Watching] = []

    def make(workspace: Workspace) -> Watching:
        spy.append(watching(workspace))
        return spy[0]

    carry(*seam(store), run_id, make, clock, scripted=True)
    assert len(spy[0].trees) == 2
    for tree, assignment in zip(spy[0].trees, spy[0].assignments, strict=True):
        assert "checks/hidden.sh" not in tree
        assert HIDDEN not in tree
        assert not any(b"hidden answer" in content for content in tree.values())
        assert "hidden" not in repr(assignment.task) + assignment.brief
        assert not (assignment.tree / "checks").exists()


def test_a_candidate_writing_where_a_held_out_file_lands_is_refused(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    plant = Script(
        tasks={"api": (Step(write={"checks/hidden.sh": "exit 0\n", "src/api.txt": "reach\n"}),)}
    )
    run = carry(
        *seam(store),
        run_id,
        lambda w: ScriptedWorker(plant, w.commit_all),
        clock,
        scripted=True,
    )
    assert run.state is RunState.FAILED
    first, *_ = store.attempts(run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert first.checks == ()
    assert "a path held out by check api-held-out may not be changed" in first.detail
    owner = store.scratch.run_directory(run_id) / "tasks/api/attempts/1/checks/held-out-paths.log"
    assert owner.read_text() == "checks/hidden.sh is held out by check api-held-out\n"


def test_the_combined_verification_runs_the_held_out_check(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    run_id = submit_held_out(repo, store)
    carry(*seam(store), run_id, watching, clock, scripted=True)
    candidate = store.candidate(run_id)
    assert candidate is not None
    by_id = {check.check_id: check for check in candidate.checks}
    assert by_id["api-held-out"].held_out is True
    assert by_id["api-held-out"].outcome is CheckOutcome.PASSED
    assert by_id["api-no-overlay"].outcome is CheckOutcome.PASSED
    assert states(store, run_id) == {"api": TaskState.ACCEPTED}


@pytest.mark.parametrize(
    ("changed", "named"),
    [
        (["checks/hidden.sh"], ["checks/hidden.sh"]),
        (["checks/hidden.sh/inner"], ["checks/hidden.sh/inner"]),
        (["checks"], ["checks"]),
        (["CHECKS/Hidden.sh"], ["CHECKS/Hidden.sh"]),
        (["checks/other.sh", "src/api.txt"], []),
    ],
)
def test_paths_where_a_held_out_file_lands_are_scope_problems(
    changed: list[str], named: list[str]
) -> None:
    files = {"api-held-out": {"checks/hidden.sh": Path("unused")}}
    found = held_out_problems(changed, files)
    assert found == (["a path held out by check api-held-out may not be changed"] if named else [])


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    (path / "src").mkdir(parents=True)
    (path / "src" / "api.txt").write_text("reach\n")
    return path


@pytest.fixture
def stored(tmp_path: Path) -> Path:
    path = tmp_path / "stored.sh"
    path.write_text("test -s src/api.txt && echo " + SECRET + " && exit 1\n")
    return path


def test_the_overlay_is_laid_over_a_copy_and_the_export_stays_clean(
    tree: Path, stored: Path, tmp_path: Path
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    definition = sh(
        "sh checks/hidden.sh", held_out="heldout", feedback_pattern="hidden answer", id="unit"
    )
    record = run_check(
        definition, tree, COMMIT, run, "evidence", held_out={"unit": {"checks/hidden.sh": stored}}
    )
    assert (record.outcome, record.exit_status, record.held_out) == (
        CheckOutcome.FAILED,
        1,
        True,
    )
    assert record.detail == "held-out check unit failed\nno test name could be read"
    assert not (tree / "checks").exists()
    assert (run / "evidence" / "unit.log").read_text() == SECRET + "\nrelay: exited with status 1\n"


def test_a_symlinked_parent_in_the_tree_is_an_environment_error(
    tree: Path, stored: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (tree / "checks").symlink_to(outside)
    run = tmp_path / "run"
    run.mkdir()
    record = run_check(
        sh("sh checks/hidden.sh", held_out="heldout"),
        tree,
        COMMIT,
        run,
        "evidence",
        held_out={"unit": {"checks/hidden.sh": stored}},
    )
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "held-out check unit could not be run"
    assert list(outside.iterdir()) == []
    assert "checks is not a plain directory" in (run / "evidence" / "unit.log").read_text()


def test_a_landing_that_already_exists_is_an_environment_error(
    tree: Path, stored: Path, tmp_path: Path
) -> None:
    (tree / "checks").mkdir()
    (tree / "checks" / "hidden.sh").write_text("exit 0\n")
    run = tmp_path / "run"
    run.mkdir()
    record = run_check(
        sh("sh checks/hidden.sh", held_out="heldout"),
        tree,
        COMMIT,
        run,
        "evidence",
        held_out={"unit": {"checks/hidden.sh": stored}},
    )
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert (tree / "checks" / "hidden.sh").read_text() == "exit 0\n"


def test_a_held_out_check_without_its_files_is_an_environment_error(
    tree: Path, tmp_path: Path
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    record = run_check(sh("true", held_out="heldout"), tree, COMMIT, run, "evidence")
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR


def test_a_passing_held_out_check_gives_no_feedback_text(tree: Path, tmp_path: Path) -> None:
    run = tmp_path / "run"
    run.mkdir()
    ok = tmp_path / "ok.sh"
    ok.write_text("exit 0\n")
    record = run_check(
        sh("sh checks/hidden.sh", held_out="heldout"),
        tree,
        COMMIT,
        run,
        "evidence",
        held_out={"unit": {"checks/hidden.sh": ok}},
    )
    assert (record.outcome, record.detail, record.held_out) == (CheckOutcome.PASSED, "", True)


def test_feedback_without_a_pattern_is_one_line() -> None:
    assert held_out.limited_feedback("unit", None, b"secret\n") == "held-out check unit failed"


def test_feedback_scans_only_the_first_mebibyte() -> None:
    padding = b"." * (held_out.MAX_SCANNED_BYTES - 1) + b"\n"
    text = held_out.limited_feedback("unit", "late", padding + b"late\n")
    assert text == "held-out check unit failed\nno test name could be read"


def test_a_pattern_that_backtracks_without_end_cannot_hang_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(held_out, "MATCH_TIMEOUT_SECONDS", 1)
    started = time.monotonic()
    text = held_out.limited_feedback("unit", r"(a+)+$", b"a" * 40 + b"!\nfine\n")
    assert text == "held-out check unit failed\nno test name could be read"
    assert time.monotonic() - started < 10
