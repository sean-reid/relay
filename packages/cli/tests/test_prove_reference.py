"""`prove --reference` through the real init, prepare and prove. Only the container is replaced,
by this machine; the overlay, the checks and the verdicts are real."""

import json
import sys
from pathlib import Path

import pytest
from mutate_support import REFERENCE, build
from test_init import origin as origin
from test_init import run_init
from test_init_lean_code import lean as lean
from test_init_lean_code import write_spec as write_lean_spec
from test_init_writing import initialized, writing_repo, writing_task

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_controller import prove_main
from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL
from relay_controller.dockerio import SandboxError
from relay_controller.main import main as controller
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from repo_fixture import Repo

FAILS = [sys.executable, "-c", "raise SystemExit(1)"]
BREAKS_BOUNDARY = REFERENCE.replace(
    "    return max(low, min(value, high))",
    "    if (low, high) == (2, 5):\n        return value\n    return max(low, min(value, high))",
)


class Flaky:
    """This machine, except that one check fails on one numbered call. A passing check runs
    twice, so the first run of the second pass of a check is its third call."""

    def __init__(self, check: str, call: int) -> None:
        self.calls: dict[str, int] = {}
        self._check = check
        self._call = call

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> Executed | tuple[CheckOutcome, int | None, str]:
        number = self.calls[definition.id] = self.calls.get(definition.id, 0) + 1
        if definition.id == self._check and number == self._call:
            definition = definition.model_copy(update={"argv": FAILS})
        return LOCAL.execute(definition, tree, log)


def on_this_machine(monkeypatch: pytest.MonkeyPatch, runner: object = LOCAL) -> None:
    monkeypatch.setattr(prove_main, "available", lambda: True)
    monkeypatch.setattr(prove_main, "container_sandboxes", lambda labels=None: object())
    monkeypatch.setattr(prove_main, "container_runner", lambda sandboxes, handoff: runner)


def prove(out: Path, root: Path, *flags: str) -> int:
    return controller(["prove", str(out), "--reference", str(root), *flags])


def test_a_reference_that_passes_every_check_is_proven_with_the_held_out_one(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"), held=True)
    on_this_machine(monkeypatch)
    assert prove(out, root) == 0
    shown = capsys.readouterr().out
    assert shown.count("1/1") == 3


def test_the_pinned_commit_alone_fails_what_the_reference_passes(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    (root / "src/clamp.py").write_text('def describe():\n    return "clamp"\n')
    on_this_machine(monkeypatch)
    assert prove(out, root) == 1


def test_a_reference_that_checks_reject_fails_the_proof_and_every_check_is_still_run(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    (root / "src/clamp.py").write_text(REFERENCE.replace("max(low, min(value, high))", "value"))
    on_this_machine(monkeypatch)
    assert prove(out, root, "--json") == 1
    found = json.loads(capsys.readouterr().out)
    assert found["proven"] is False
    assert [(item["check"], item["passes"]) for item in found["checks"]] == [
        ("basic", 0),
        ("upper", 0),
    ]


def test_a_held_out_check_that_rejects_the_reference_fails_the_proof(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",), held=True)
    (root / "src/clamp.py").write_text(BREAKS_BOUNDARY)
    on_this_machine(monkeypatch)
    assert prove(out, root, "--json") == 1
    found = json.loads(capsys.readouterr().out)
    assert found["proven"] is False
    by = {item["check"]: item for item in found["checks"]}
    assert by["basic"]["passes"] == 1
    assert by["boundary"]["passes"] == 0
    assert by["boundary"]["exit_status"] == 1


def test_every_run_runs_every_check(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    on_this_machine(monkeypatch)
    assert prove(out, root, "--runs", "3") == 0
    shown = capsys.readouterr()
    assert shown.out.count("3/3") == 2
    assert [shown.err.count(f"run {number} of 3") for number in (1, 2, 3)] == [1, 1, 1]


def test_a_check_that_fails_on_one_run_in_four_is_three_of_four_and_not_proven(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    on_this_machine(monkeypatch, Flaky("upper", 3))
    assert prove(out, root, "--runs", "4", "--json") == 1
    captured = capsys.readouterr()
    assert "run 4 of 4" in captured.err
    found = json.loads(captured.out)
    assert found["proven"] is False
    assert [(item["check"], item["passes"], item["runs"]) for item in found["checks"]] == [
        ("basic", 4, 4),
        ("upper", 3, 4),
    ]


class Interrupted:
    def __init__(self, error: BaseException) -> None:
        self._error = error

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> Executed | tuple[CheckOutcome, int | None, str]:
        raise self._error


@pytest.mark.parametrize(
    "error", [KeyboardInterrupt(), SandboxError("the daemon stopped")], ids=repr
)
def test_a_runner_that_raises_has_this_processs_containers_removed(
    error: BaseException,
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    removed: list[str] = []
    on_this_machine(monkeypatch, Interrupted(error))
    monkeypatch.setattr(prove_main, "remove_ours", lambda: removed.append("ours"))
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            prove(out, root)
    else:
        assert prove(out, root) == 3
        assert "the daemon stopped" in capsys.readouterr().err
    assert removed == ["ours"]


def test_a_handoff_with_only_a_documentation_task_has_no_check_to_run(
    origin: Repo, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out, result = initialized(tmp_path, origin)
    assert result.problems == []
    assert prepare(out, origin.root).ready
    (tmp_path / "ref").mkdir()
    assert prove(out, tmp_path / "ref") == 2
    assert "no check to run" in capsys.readouterr().err


def test_checks_of_a_documentation_task_are_listed_as_not_run_beside_a_code_task(
    origin: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = {
        "id": "code",
        "kind": "code",
        "goal": "Write the note.",
        "writable_paths": ["src/note.txt"],
        "checks": ["unit"],
    }
    check = {"id": "unit", "argv": ["true"], "timeout_seconds": 5}
    out, result = run_init(
        tmp_path, writing_repo(origin), tasks=[code, writing_task()], checks=[check]
    )
    assert result.problems == []
    assert prepare(out, origin.root).ready
    root = tmp_path / "ref"
    (root / "src").mkdir(parents=True)
    (root / "src/note.txt").write_text("a note\n")
    on_this_machine(monkeypatch)
    assert prove(out, root, "--json") == 0
    found = json.loads(capsys.readouterr().out)
    assert [(item["check"], item["passes"]) for item in found["checks"]] == [("unit", 1)]
    assert {item["check"] for item in found["not_run"]} >= {"guide-sections", "guide-links"}
    assert all("documentation task" in item["reason"] for item in found["not_run"])


def test_a_reference_with_nothing_a_task_may_write_is_refused(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",), reference={"tests/test_basic.py": "x = 1\n"})
    on_this_machine(monkeypatch)
    assert prove(out, root) == 2
    assert "holds no file a task may write" in capsys.readouterr().err


def test_docker_that_does_not_answer_is_exit_four(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    monkeypatch.setattr(prove_main, "available", lambda: False)
    assert prove(out, root) == 4
    assert "needs Docker" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--runs", "0"], ["--runs", "51"], ["--runs", "many"]], ids=str)
def test_a_bad_run_count_is_a_usage_error(flags: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        controller(["prove", "somewhere", "--reference", "ref", *flags])
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    "flags",
    [
        ["--runs", "2"],
        ["--reference", "ref", "--fakes"],
        ["--reference", "ref", "--runner", "local"],
    ],
    ids=str,
)
def test_flags_that_do_not_go_with_each_other_are_refused(
    flags: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert controller(["prove", "somewhere", *flags]) == 2
    assert "--" in capsys.readouterr().err


LEAN_SPEC_CHECK = {
    "id": "unit",
    "argv": ["relay-lean-test", "tests/DefsTest.lean"],
    "timeout_seconds": 600,
}


def lean_report(flagged: str) -> str:
    named = '{"name": "doubles", "passed": true}'
    return (
        'relay-lean-test: {"finished": true, "files": {"tests/DefsTest.lean": ['
        + named
        + f']}}, "flagged": {flagged}}}\n'
    )


class Reporting:
    """A Lean test run that passes and prints the report `relay-lean-test` prints."""

    def __init__(self, flagged: str) -> None:
        self._text = lean_report(flagged)

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        log.write_text(self._text)
        return Executed(CheckOutcome.PASSED, 0, "")


@pytest.mark.parametrize(
    ("flagged", "code"),
    [("[]", 0), ('[{"path": "Lib/Defs.lean", "reason": "sorry"}]', 1)],
    ids=["clean", "sorry-in-a-writable-file"],
)
def test_a_sorry_in_a_file_the_task_may_write_fails_a_lean_test_as_it_does_for_a_worker(
    flagged: str,
    code: int,
    lean: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = tmp_path / "handoff"
    assert initialize(write_lean_spec(tmp_path / "spec"), out, lean.root).problems == []
    assert prepare(out, lean.root).ready
    root = tmp_path / "ref"
    (root / "Lib").mkdir(parents=True)
    (root / "Lib/Defs.lean").write_text("def double (n : Nat) : Nat := n + n\n")
    on_this_machine(monkeypatch, Reporting(flagged))
    assert prove(out, root) == code


def test_a_check_shared_by_a_code_and_a_documentation_task_is_not_also_listed_as_not_run(
    origin: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = {
        "id": "code",
        "kind": "code",
        "goal": "Write the note.",
        "writable_paths": ["src/note.txt"],
        "checks": ["unit"],
    }
    check = {"id": "unit", "argv": ["true"], "timeout_seconds": 5}
    out, result = run_init(
        tmp_path, writing_repo(origin), tasks=[code, writing_task(checks=["unit"])], checks=[check]
    )
    assert result.problems == []
    assert prepare(out, origin.root).ready
    root = tmp_path / "ref"
    (root / "src").mkdir(parents=True)
    (root / "src/note.txt").write_text("a note\n")
    on_this_machine(monkeypatch)
    assert prove(out, root, "--json") == 0
    found = json.loads(capsys.readouterr().out)
    assert "unit" not in {item["check"] for item in found["not_run"]}
