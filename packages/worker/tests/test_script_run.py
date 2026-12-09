"""relay-worker run --script: what it refuses, what it never starts, and what it writes."""

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from held_out_support import submit_held_out
from loop_harness import KEY, Machine
from loop_harness import machine as machine
from loop_harness import submit as submit
from script_support import SCRIPT, argv, submit_foreign
from script_support import one_shot as one_shot
from scripted import REPORT, ScriptedSandbox
from slice_support import GOOD, init_repo, submit_local_slice
from spend_support import leave

from bundle_fixture import seam
from relay_controller.checks import LOCAL
from relay_controller.environments import Sandboxes
from relay_controller.local import carry
from relay_controller.scripted import Script, Step, WorkerCrashError
from relay_controller.session import ControllerError
from relay_controller.worker import Assignment
from relay_domain.states import RunState
from relay_store.evidence import FileEvidence
from relay_store.local import LocalStore
from relay_worker import run as run_module
from relay_worker.main import main
from relay_worker.script_hold import NOT_COVERED, WORKED_BY_MODEL
from relay_worker.scripted_attempts import ScriptedAttempts


class Failing(FileEvidence):
    """The store of evidence, down."""

    def write(self, *args: Any, **kwargs: Any) -> None:
        raise OSError("the evidence store is down")


def test_run_refuses_a_run_with_a_task_the_script_lacks(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_foreign(tmp_path, machine.store)
    before = machine.store.run(run_id)
    assert main(argv(machine, "run", "--script", SCRIPT, target=run_id)) == 2
    assert capsys.readouterr().err.strip() == f"run {run_id}: {NOT_COVERED}"
    assert machine.store.run(run_id) == before
    assert machine.store.tasks(run_id) == ()


def test_run_refuses_a_run_a_model_already_worked(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit("half-done", at=datetime.now(UTC))
    leave(machine.store, run_id, "api", 1, settled=0, month="2026-11")
    assert main(argv(machine, "run", "--script", SCRIPT, target=run_id)) == 2
    assert capsys.readouterr().err.strip() == f"run {run_id}: {WORKED_BY_MODEL}"
    assert machine.store.tasks(run_id) == ()


def test_the_provider_key_is_gone_from_every_child_process_of_a_scripted_run(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    environments: list[dict[str, str]] = []

    class Recording(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            environments.append(dict(kwargs.get("env") or os.environ))
            super().__init__(*args, **kwargs)

    run_id = submit("one", at=datetime.now(UTC))
    monkeypatch.setattr(subprocess, "Popen", Recording)
    assert os.environ["RELAY_PROVIDER_API_KEY"] == KEY
    assert main(argv(machine, "run", "--script", SCRIPT, target=run_id)) == 0
    assert environments
    assert all("RELAY_PROVIDER_API_KEY" not in env for env in environments)
    assert all(KEY not in value for env in environments for value in env.values())


def test_an_unscripted_run_starts_exactly_one_gateway(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def writes(tree: Path, out: Path) -> int:
        (tree / "src/api.txt").write_text("reach\n")
        (out / "session.json").write_text(json.dumps({"turns": 1, "subtype": "success"}))
        (out / "result.json").write_text(json.dumps(REPORT))
        return 0

    monkeypatch.setattr(run_module, "make_sandboxes", lambda: Sandboxes(ScriptedSandbox(writes)))
    run_id = submit("live", at=datetime.now(UTC))
    status = main(argv(machine, "run", "--provider-base", machine.api_base, target=run_id))
    assert status == 0
    assert len(one_shot) == 1


@pytest.mark.parametrize("name", ["../escape.txt", "/etc/escape.txt", "a/../../escape.txt"])
def test_a_script_path_outside_the_tree_is_refused_when_the_script_is_read(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    submit: Callable[..., str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    name: str,
) -> None:
    run_id = submit("one", at=datetime.now(UTC))
    path = tmp_path / "escape.json"
    path.write_text(json.dumps({"tasks": {"api": [{"write": {name: "x\n"}}]}}))
    assert main(argv(machine, "run", "--script", str(path), target=run_id)) == 2
    assert capsys.readouterr().err.startswith("escape.json: ")
    assert machine.store.tasks(run_id) == ()


def test_a_script_path_through_a_symlink_out_of_the_tree_writes_nothing_outside(
    machine: Machine,
    one_shot: list[dict[str, Any]],
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    repo = init_repo(tmp_path / "linked-project")
    (repo.root / "link").symlink_to(outside)
    repo.git("add", "--", "link")
    repo.commit("add a link")

    def one_task(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]

    def its_check(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]

    run_id = submit_local_slice(repo, machine.store, one_task, its_check, datetime.now(UTC))
    path = tmp_path / "link.json"
    path.write_text(json.dumps({"tasks": {"api": [{"write": {"link/escape.txt": "x\n"}}] * 3}}))
    status = main(argv(machine, "run", "--script", str(path), target=run_id))
    assert status == 1
    assert list(outside.iterdir()) == []
    assert machine.store.run(run_id).state is not RunState.PUBLISHING


def test_a_held_out_check_under_a_local_runner_still_raises_the_secrecy_error(
    machine: Machine, tmp_path: Path
) -> None:
    store = machine.store
    run_id = submit_held_out(init_repo(tmp_path / "held-project"), store, at=datetime.now(UTC))
    records, inputs, scratch = seam(store)

    def make(workspace: Any) -> ScriptedAttempts:
        return ScriptedAttempts(GOOD, workspace.commit_all, scratch, FileEvidence(scratch))

    with pytest.raises(ControllerError, match="held-out check api-held-out"):
        carry(records, inputs, scratch, run_id, make, runner=LOCAL)
    assert store.run(run_id).state is RunState.QUEUED


def attempt_of(store: LocalStore, run_id: str, tree: Path) -> Assignment:
    manifest = store.manifest(store.run(run_id).input_revision)
    return Assignment(
        run_id=run_id,
        task=manifest.tasks[0],
        route_policy=manifest.tasks[0].route_policy,
        rung=0,
        attempt_id="api-1",
        number=1,
        base_commit="b" * 40,
        tree=tree,
        brief="",
    )


class Quiet:
    """A store of evidence that takes writes."""

    def write(self, *args: Any, **kwargs: Any) -> None:
        return None


def test_an_attempt_whose_evidence_store_is_down_crashes_instead_of_being_accepted(
    machine: Machine,
    submit: Callable[..., str],
    tree: Path,
    commit: Callable[[Path, str], str],
) -> None:
    run_id = submit("one")
    scratch = machine.store.scratch
    worker = ScriptedAttempts(GOOD, commit, scratch, Failing(scratch))
    with pytest.raises(OSError, match="the evidence store is down"):
        worker.work(attempt_of(machine.store, run_id, tree))


def test_an_attempt_whose_local_evidence_cannot_be_written_crashes_instead_of_being_accepted(
    machine: Machine,
    submit: Callable[..., str],
    tree: Path,
    commit: Callable[[Path, str], str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(self: FileEvidence, *args: Any, **kwargs: Any) -> None:
        raise OSError("the disk is full")

    monkeypatch.setattr(FileEvidence, "write", refuse)
    run_id = submit("one")
    worker = ScriptedAttempts(GOOD, commit, machine.store.scratch, Quiet())  # type: ignore[arg-type]
    with pytest.raises(OSError, match="the disk is full"):
        worker.work(attempt_of(machine.store, run_id, tree))


def test_a_crashing_step_raises_its_own_error_when_the_evidence_store_is_down(
    machine: Machine,
    submit: Callable[..., str],
    tree: Path,
    commit: Callable[[Path, str], str],
) -> None:
    run_id = submit("one")
    script = Script(tasks={"api": (Step(crash=True),)})
    scratch = machine.store.scratch
    worker = ScriptedAttempts(script, commit, scratch, Failing(scratch))
    with pytest.raises(WorkerCrashError, match="scripted crash"):
        worker.work(attempt_of(machine.store, run_id, tree))
