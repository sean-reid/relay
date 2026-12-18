"""`prove --reference` through the real init, prepare and prove. Only the container is replaced,
by this machine; the overlay, the checks and the verdicts are real."""

import json
import sys
from pathlib import Path

import pytest
from mutate_support import REFERENCE, build

from relay_controller import prove_main
from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL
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
    assert shown.count("passed 1/1") == 3
    assert "FAILED" not in shown


def test_the_pinned_commit_alone_fails_what_the_reference_passes(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, root = build(repo, tmp_path, ("basic",))
    (root / "src/clamp.py").write_text('def describe():\n    return "clamp"\n')
    on_this_machine(monkeypatch)
    assert prove(out, root) == 1


def test_a_reference_that_a_check_rejects_stops_at_that_check(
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
    assert [item["failed_runs"] for item in found["checks"]] == [[1]]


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
    assert by["basic"]["failed_runs"] == []
    assert by["boundary"]["failed_runs"] == [1]
    assert by["boundary"]["exit_status"] == 1


def test_every_seed_runs_every_check_once(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    on_this_machine(monkeypatch)
    assert prove(out, root, "--seeds", "3") == 0
    shown = capsys.readouterr()
    assert shown.out.count("passed 3/3") == 2
    assert [shown.err.count(f"run {number} of 3") for number in (1, 2, 3)] == [2, 2, 2]


def test_a_check_that_fails_on_a_later_run_is_reported_and_ends_the_passes(
    repo: Repo,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out, root = build(repo, tmp_path, ("basic", "upper"))
    runner = Flaky("upper", 3)
    on_this_machine(monkeypatch, runner)
    assert prove(out, root, "--seeds", "4") == 1
    shown = capsys.readouterr()
    assert "run 3 of 4" not in shown.err
    assert "FAILED on run 2 of 4" in shown.out
    assert "passed 2/4" in shown.out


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


@pytest.mark.parametrize(
    "flags", [["--seeds", "0"], ["--seeds", "51"], ["--seeds", "many"]], ids=str
)
def test_a_bad_seed_count_is_a_usage_error(flags: list[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        controller(["prove", "somewhere", "--reference", "ref", *flags])
    assert stopped.value.code == 2


@pytest.mark.parametrize(
    "flags",
    [
        ["--seeds", "2"],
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
