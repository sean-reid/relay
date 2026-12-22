"""What surrounds a snapshot check: its faults keep their kind, a handoff error stops the task at
once, a dependent task is refused, and the places that pick checks by adapter handle it."""

import dataclasses
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from check_support import definition
from enduring_support import HOUR2, api, default_limits, go
from prove_support import prepared, replace
from question_support import Ticking
from slice_support import GOOD, Submit, altered
from snapshot_support import COMMIT, ROWS, run, snapshot, tree

from relay_controller.check_result import (
    Executed,
    Fault,
    is_handoff_error,
    is_sandbox_failure,
    sandbox_failed_line,
)
from relay_controller.checks import LOCAL, run_check
from relay_controller.main import main
from relay_controller.prove import prove
from relay_controller.prove_handoff import load_handoff
from relay_controller.recheck import RecheckError, definition_of
from relay_controller.vet_wrong import commands_of, snapshot_tasks
from relay_controller.workspace import Workspace
from relay_domain.acceptance import AcceptanceManifest, CheckDefinition, CheckOutcome
from relay_domain.manifest import RunManifest
from relay_domain.opening import opened
from relay_domain.states import AttemptState, TaskState
from relay_domain.tasks import AttemptRecord, CheckRecord
from relay_store.local import LocalStore
from repo_fixture import Repo

SLICE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice"
DIFF = "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nothing yet\n+reach\n"
UNAPPLICABLE = DIFF.replace("nothing yet", "something else")


class BaseFails:
    """The local runner, except that a run in `base` ends in a sandbox failure."""

    def __init__(self, base: Path, fault: Fault) -> None:
        self._base, self._fault = base, fault

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        if self._base in (tree, *tree.parents):
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return Executed(
            CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("no room"), self._fault
        )


def test_a_sandbox_failure_on_the_base_run_keeps_its_kind_and_is_no_handoff_error(
    tmp_path: Path,
) -> None:
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    runner = BaseFails(work, Fault.SANDBOX)
    record = run_check(
        snapshot(), work, COMMIT, tmp_path / "run", "evidence", runner, base_tree=base
    )
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert is_sandbox_failure(record.detail)
    assert not is_handoff_error(record.detail)


def test_a_diff_that_does_not_apply_is_a_handoff_error(tmp_path: Path) -> None:
    record = run(tmp_path, ROWS, diff="--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nope\n+yes\n")
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert is_handoff_error(record.detail)


def test_a_held_out_handoff_error_is_a_fixed_line_that_still_reads_as_one(tmp_path: Path) -> None:
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    secret = tmp_path / "secret.diff"
    secret.write_text("--- stdout\n+++ stdout\n@@ -1 +1 @@\n-nope\n+yes\n")
    check = snapshot(held_out="heldout/table")
    record = run_check(
        check,
        work,
        COMMIT,
        tmp_path / "run",
        "evidence",
        held_out={check.id: {"table.diff": secret}},
        base_tree=base,
    )
    assert record.detail == "held-out check unit has a handoff error"
    assert is_handoff_error(record.detail)


def test_the_expected_diff_is_not_in_the_tree_the_held_out_command_runs_in(
    tmp_path: Path,
) -> None:
    base = tree(tmp_path, "base", "alpha 1\n")
    work = tree(tmp_path, "candidate", "alpha 1\n")
    for path in (base, work):
        (path / "table.diff").unlink()
    (tmp_path / "run").mkdir()
    secret = tmp_path / "secret.diff"
    secret.write_text("--- stdout\n+++ stdout\n@@ -1 +1 @@\n-ALPHA 1\n+ALPHA 2\n")
    peek = definition(
        sys.executable,
        "-c",
        "import os, sys; sys.exit(7 if os.path.exists('table.diff') else 0)",
        adapter="snapshot",
        expected_diff="table.diff",
        held_out="heldout/table",
    )
    record = run_check(
        peek,
        work,
        COMMIT,
        tmp_path / "run",
        "evidence",
        held_out={peek.id: {"table.diff": secret}},
        base_tree=base,
    )
    assert record.exit_status != 7


def run_loop(repo: Repo, submit_slice: Submit, diff: str) -> tuple[str, Ticking]:
    repo.write("expected.diff", diff)
    repo.commit("add the expected diff")

    def acceptance(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.2"
        replace(
            checks,
            "api-has-reach",
            adapter="snapshot",
            argv=["cat", "src/api.txt"],
            expected_diff="expected.diff",
            protected_paths=["expected.diff"],
        )

    return submit_slice(default_limits, acceptance), Ticking()


@pytest.mark.parametrize("enduring", [True, False])
def test_a_handoff_error_blocks_the_task_at_once_in_either_mode(
    store: LocalStore, repo: Repo, submit_slice: Submit, enduring: bool
) -> None:
    run_id, clock = run_loop(repo, submit_slice, UNAPPLICABLE)
    script = altered(api=GOOD.tasks["api"] * 10)
    clock.wait(HOUR2)
    go(store, run_id, clock, script, enduring=enduring)
    found = api(store, run_id)
    assert (found.state, found.attempts) == (TaskState.BLOCKED, 1)
    assert is_handoff_error(found.blocker.split(": ", 1)[-1]) or "handoff error" in found.blocker


def test_a_candidate_that_makes_the_change_passes_through_the_loop(
    store: LocalStore, repo: Repo, submit_slice: Submit
) -> None:
    run_id, clock = run_loop(repo, submit_slice, DIFF)
    clock.wait(HOUR2)
    go(store, run_id, clock, enduring=True)
    assert api(store, run_id).state is not TaskState.BLOCKED


def snapshot_edit(**fields: Any) -> Any:
    def edit(checks: dict[str, Any]) -> None:
        checks["schema_version"] = "1.2"
        replace(
            checks,
            "api-has-reach",
            **{
                "adapter": "snapshot",
                "argv": [sys.executable, "report.py"],
                "expected_diff": "table.diff",
            }
            | fields,
        )

    return edit


FILES = {
    "report.py": "print('alpha 1')\n",
    "table.diff": "--- stdout\n+++ stdout\n@@ -1 +1 @@\n-alpha 1\n+alpha 2\n",
}


def test_prepare_refuses_a_snapshot_check_on_a_task_that_depends_on_another(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    def edit(checks: dict[str, Any]) -> None:
        snapshot_edit(protected_paths=["report.py", "table.diff"])(checks)
        checks["checks"][2] = checks["checks"][0] | {"id": "guide-covers-both"}

    with pytest.raises(AssertionError) as error:
        prepared(repo, acceptance=edit, files=FILES)
    assert "depends on other tasks and has the snapshot check guide-covers-both" in str(error.value)


def test_prove_refuses_a_snapshot_check_on_a_dependent_task(repo: Repo, tmp_path: Path) -> None:
    directory = prepared(repo, acceptance=snapshot_edit(protected_paths=["report.py"]), files=FILES)
    handoff = load_handoff(directory)
    tasks = tuple(
        task.model_copy(update={"depends_on": ("cli",)}) if task.id == "api" else task
        for task in handoff.manifest.tasks
    )
    changed = dataclasses.replace(
        handoff, manifest=handoff.manifest.model_copy(update={"tasks": tasks})
    )
    report = prove(changed, tmp_path / "scratch", LOCAL)
    (line,) = [item for item in report.lines if item.check == "api-has-reach"]
    assert line.classification.value == "wrong_reason"
    assert "the task depends on other tasks" in line.reason


def test_prove_calls_a_snapshot_check_weak_when_its_snapshot_files_are_not_protected(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    files = FILES | {
        "report.py": "import pathlib\nprint('alpha 1')\npathlib.Path('out.txt').write_text('x')\n"
    }
    edit = snapshot_edit(snapshot_files=["out.txt"], protected_paths=["report.py", "table.diff"])
    directory = prepared(repo, acceptance=edit, files=files)
    main(["prove", str(directory), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    found = {c["id"]: c for t in document["tasks"] for c in t["checks"]}["api-has-reach"]
    assert (found["classification"], found["strength"]) == ("fails", "weak")


def test_prove_calls_it_adequate_once_the_snapshot_files_are_protected_too(
    repo: Repo, capsys: pytest.CaptureFixture[str]
) -> None:
    files = FILES | {
        "report.py": "import pathlib\nprint('alpha 1')\npathlib.Path('out.txt').write_text('x')\n"
    }
    edit = snapshot_edit(
        snapshot_files=["out.txt"], protected_paths=["report.py", "table.diff", "out.txt"]
    )
    directory = prepared(repo, acceptance=edit, files=files)
    main(["prove", str(directory), "--runner", "local", "--json"])
    document = json.loads(capsys.readouterr().out)
    found = {c["id"]: c for t in document["tasks"] for c in t["checks"]}["api-has-reach"]
    assert found["strength"] == "adequate"


def test_vet_leaves_a_task_with_a_snapshot_check_out(repo: Repo) -> None:
    directory = prepared(repo, acceptance=snapshot_edit(protected_paths=["report.py"]), files=FILES)
    handoff = load_handoff(directory)
    api_task = handoff.manifest.tasks[0]
    assert commands_of(handoff, api_task) == []
    assert [task.id for task in snapshot_tasks(handoff, set())] == ["api"]
    assert snapshot_tasks(handoff, {"api"}) == []
    cli = handoff.manifest.tasks[1]
    assert [item.id for item in commands_of(handoff, cli)] == ["cli-present"]


def test_the_check_a_snapshot_cannot_be_run_again_by_recheck() -> None:
    run_data = yaml.safe_load((SLICE / "run.yaml").read_text())
    run_data["tasks"][0]["acceptance_checks"] = ["table"]
    manifest = RunManifest.model_validate(run_data)
    check = snapshot().model_dump(mode="json") | {"id": "table"}
    acceptance = AcceptanceManifest.model_validate({"schema_version": "1.2", "checks": [check]})
    digest = "d" * 64
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id="run-00000001",
        task_id=manifest.tasks[0].id,
        attempt_id="api-1",
        number=1,
        input_revision=digest,
        state=AttemptState.REJECTED,
        version=3,
        holder="local",
        fencing_token=1,
        base_commit="1" * 40,
        checks=(
            CheckRecord(
                check_id="table",
                version=1,
                adapter=check["adapter"],
                outcome=CheckOutcome.FAILED,
                commit="a" * 40,
                detail="the output differs",
            ),
        ),
        updated_at=datetime(2026, 11, 25, 12, 0, tzinfo=UTC),
    )
    view = opened("run-00000001", manifest, acceptance, attempt, None)
    with pytest.raises(RecheckError, match="only command checks run here"):
        definition_of(view, "table")


def test_checked_exports_a_separate_base_only_when_the_candidate_is_not_the_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from relay_controller import verify

    exported: list[str] = []
    removed: list[Path] = []

    class Tracked(Workspace):
        def export(self, commit: str, name: str) -> Path:
            exported.append(f"{commit}:{name}")
            return super().export(commit, name)

        def remove(self, tree: Path) -> None:
            removed.append(tree)
            super().remove(tree)

    source = Repo(tmp_path / "source")
    source.root.mkdir()
    source.git("init", "--quiet")
    source.write("report.py", "print('x')\n")
    first = source.commit("one")
    source.write("report.py", "print('y')\n")
    second = source.commit("two")
    bundle = tmp_path / "source.bundle"
    from relay_cli.source import write_bundle

    source.git("update-ref", f"refs/relay/checkpoints/{second}", second)
    write_bundle(source.root, second, bundle)
    workspace = Tracked(tmp_path / "ws", datetime.now(UTC))
    workspace.import_bundle(bundle, second)
    check = definition(sys.executable, "report.py", adapter="snapshot", expected_diff="table.diff")
    seen: list[Path | None] = []

    def remember(*args: Any, **kw: Any) -> tuple[()]:
        seen.append(args[-1])
        return ()

    monkeypatch.setattr(verify, "run_all_checks", remember)

    verify.checked(workspace, [check], second, "same", tmp_path / "run", "e")
    assert exported == [f"{second}:same"]
    assert seen[-1] == removed[0]

    exported.clear()
    removed.clear()
    verify.checked(workspace, [check], second, "other", tmp_path / "run", "e", base=first)
    assert exported == [f"{second}:other", f"{first}:other-base"]
    assert seen[-1] != removed[-1] or len(set(removed)) == 2
    assert len(set(removed)) == 2

    exported.clear()
    removed.clear()
    verify.checked(
        workspace, [check], second, "laid", tmp_path / "run", "e", overlay=lambda tree: None
    )
    assert exported == [f"{second}:laid", f"{second}:laid-base"]
    assert len(set(removed)) == 2
