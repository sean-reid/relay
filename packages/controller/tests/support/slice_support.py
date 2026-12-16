import json
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml

import relay_cli.prepare
from relay_cli.carry import CarryFrom
from relay_cli.gates import gross_ceiling
from relay_cli.handoff_notes import NotesFrom
from relay_cli.prepare import Prepared, prepare
from relay_cli.submit import submit
from relay_controller.local import _Session
from relay_controller.scripted import Script, ScriptedWorker, Step, load_script
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.events import Actor, ActorKind
from relay_domain.evidence import Evidence
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.scopes import task_scope
from relay_domain.splitting import SplitPlan
from relay_domain.states import TaskState
from relay_store.evidence import EvidenceStore
from relay_store.inputs import Inputs
from relay_store.local import LocalStore
from relay_store.records import Records
from repo_fixture import Repo, isolated_git

Clock = Callable[[], datetime]
Submit = Callable[..., str]
SLICE = Path(__file__).parents[4] / "fixtures" / "handoffs" / "local-slice"
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
GOOD = load_script(SLICE / "script.json")
SPLIT = SLICE.parent / "split-slice"
PLANNED = load_script(SPLIT / "script.json")


_TEMPLATE: tempfile.TemporaryDirectory[str] | None = None


def _template() -> Path:
    global _TEMPLATE
    if _TEMPLATE is None:
        _TEMPLATE = tempfile.TemporaryDirectory(prefix="relay-template-")
        with isolated_git(Path(_TEMPLATE.name) / "home"):
            made = Repo(Path(_TEMPLATE.name) / "repo")
            made.root.mkdir(parents=True)
            made.git("init", "--quiet")
            made.git("remote", "add", "origin", "git@github.com:OWNER/REPO.git")
            made.write("README.md", "# demo\n")
            made.write("src/api.txt", "nothing yet\n")
            made.commit("initial")
    return Path(_TEMPLATE.name) / "repo"


def init_repo(root: Path) -> Repo:
    """A checkout with one commit holding the files the local-slice handoff works on."""
    shutil.copytree(_template(), root, symlinks=True)
    return Repo(root)


def prepare_slice(
    repo: Repo,
    manifest: Callable[[dict[str, Any]], None] | None = None,
    acceptance: Callable[[dict[str, Any]], None] | None = None,
    *,
    unfunded: bool = False,
    carry_from: CarryFrom | None = None,
    notes_from: NotesFrom | None = None,
    ready: bool = True,
    fixture: Path = SLICE,
) -> tuple[Path, Prepared]:
    """Prepare the local-slice handoff from a real checkout, optionally altered, and leave the
    directory for the caller.

    `unfunded` skips prepare's check that a budget pays for one request on its route, for the
    tests of what the gateway does with a budget that does not."""
    directory = repo.root / ".relay" / "handoffs" / "slice"
    shutil.rmtree(directory, ignore_errors=True)
    directory.mkdir(parents=True)
    run = yaml.safe_load((fixture / "run.yaml").read_text())
    checks = json.loads((fixture / "acceptance.json").read_text())
    if manifest is not None:
        manifest(run)
    if acceptance is not None:
        acceptance(checks)
    repo.git("remote", "set-url", "origin", f"git@github.com:{run['source']['repository']}.git")
    (directory / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))
    (directory / "acceptance.json").write_text(json.dumps(checks))
    (directory / "brief.md").write_text("# Goal\n\nDescribe reach in three places.\n")
    (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
    decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
    (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    skipped = patch.object(relay_cli.prepare, "funding_problems", return_value=[])
    with skipped if unfunded else nullcontext():
        prepared = prepare(directory, repo.root, carry_from=carry_from, notes_from=notes_from)
    assert prepared.ready == ready, prepared.problems
    assert prepared.manifest is not None
    return directory, prepared


def submit_slice_to(
    repo: Repo,
    records: Records,
    inputs: Inputs,
    manifest: Callable[[dict[str, Any]], None] | None = None,
    acceptance: Callable[[dict[str, Any]], None] | None = None,
    at: datetime = T0,
    *,
    unfunded: bool = False,
    carry_from: CarryFrom | None = None,
    notes_from: NotesFrom | None = None,
    fixture: Path = SLICE,
) -> str:
    """Prepare and submit the local-slice handoff from a real checkout, optionally altered."""
    directory, prepared = prepare_slice(
        repo,
        manifest,
        acceptance,
        unfunded=unfunded,
        carry_from=carry_from,
        notes_from=notes_from,
        fixture=fixture,
    )
    assert prepared.manifest is not None
    ceiling = str(gross_ceiling(prepared.manifest, prepared.carried, prepared.shares))
    run_id = submit(directory, records, inputs, OWNER, at, approve_ceiling=ceiling).run.run_id
    shutil.rmtree(directory)
    return run_id


def submit_local_slice(
    repo: Repo,
    store: LocalStore,
    manifest: Callable[[dict[str, Any]], None] | None = None,
    acceptance: Callable[[dict[str, Any]], None] | None = None,
    at: datetime = T0,
    *,
    unfunded: bool = False,
) -> str:
    return submit_slice_to(repo, store, store, manifest, acceptance, at, unfunded=unfunded)


def scripted(script: Script = GOOD) -> Callable[[Workspace], Worker]:
    return lambda workspace: ScriptedWorker(script, workspace.commit_all)


class Metered(ScriptedWorker):
    """Plays the script and leaves an evidence file for each attempt, as a real worker does."""

    def __init__(
        self,
        evidence: EvidenceStore,
        script: Script,
        workspace: Workspace,
        spends: dict[str, int] | None = None,
        refused: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(script, workspace.commit_all)
        self.evidence = evidence
        self.spends = spends or {}
        self.refused = refused

    def work(self, assignment: Assignment) -> TaskResult:
        result = super().work(assignment)
        self._leave(assignment)
        if assignment.attempt_id in self.refused:
            return result.model_copy(update={"budget_spent": True})
        return result

    def plan(self, assignment: Assignment) -> SplitPlan:
        plan = super().plan(assignment)
        self._leave(assignment)
        return plan

    def _leave(self, assignment: Assignment) -> None:
        item = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            model="sonnet",
            effort="medium",
            max_output_tokens=1000,
            max_turns=5,
            outcome="completed",
            ledger_nanos=(nanos := self.spends.get(assignment.attempt_id, 12_500_000)),
            ledger_usd=str(Decimal(nanos).scaleb(-9)),
            **(
                {
                    "refusal_reason": "funds",
                    "refusal_scope": task_scope(assignment.run_id, assignment.task.id),
                    "refusal_limit_usd": "1",
                }
                if assignment.attempt_id in self.refused
                else {}
            ),
        )
        self.evidence.write(
            assignment.run_id,
            assignment.task.id,
            assignment.attempt_id,
            item.model_dump_json().encode(),
        )


def metered(
    evidence: EvidenceStore,
    script: Script = GOOD,
    spends: dict[str, int] | None = None,
    refused: frozenset[str] = frozenset(),
) -> Callable[[Workspace], Worker]:
    return lambda workspace: Metered(evidence, script, workspace, spends, refused)


def altered(**steps: tuple[Step, ...]) -> Script:
    return Script(tasks={**GOOD.tasks, **steps})


def write(path: str, text: str, **more: Any) -> Step:
    return Step(write={path: text}, **more)


def states(store: LocalStore, run_id: str) -> dict[str, TaskState]:
    return {task.task_id: task.state for task in store.tasks(run_id)}


def show(store: LocalStore, run_id: str, spec: str) -> str:
    repo = store.scratch.workspace(run_id) / "repo.git"
    done = subprocess.run(
        ["git", "-C", str(repo), "show", spec], capture_output=True, text=True, check=True
    )
    return done.stdout


class Planting(ScriptedWorker):
    """Plays the script, except that listed tasks commit whatever `plant` leaves in the tree."""

    def __init__(
        self,
        commit: Callable[[Path, str], str],
        plant: dict[str, Callable[[Path], None]],
    ) -> None:
        super().__init__(GOOD, commit)
        self._commit_all = commit
        self._plant = plant

    def work(self, assignment: Assignment) -> TaskResult:
        plant = self._plant.get(assignment.task.id)
        if plant is None:
            return super().work(assignment)
        plant(assignment.tree)
        return TaskResult(
            status=ResultStatus.CANDIDATE,
            summary="planted",
            candidate_commit=self._commit_all(assignment.tree, "planted"),
            artifacts=(),
            checks_claimed=(),
            uncertainties=(),
            proposed_decisions=(),
            next_context="",
        )


def planting(**plant: Callable[[Path], None]) -> Callable[[Workspace], Worker]:
    return lambda workspace: Planting(workspace.commit_all, plant)


def stop_at(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    def stop(self: _Session, *args: Any, **kwargs: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(_Session, name, stop)
