import json
import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from slice_support import T0

from relay_cli.carry import CarryFrom
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.scripted import ScriptedWorker, load_script
from relay_controller.worker import Assignment
from relay_domain.events import Actor, ActorKind
from relay_domain.results import TaskResult
from relay_store.local import LocalStore
from repo_fixture import Repo

HELD_OUT = Path(__file__).parents[4] / "fixtures" / "handoffs" / "held-out"
SCRIPT = load_script(HELD_OUT / "script.json")
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
HIDDEN = "heldout/iso-tests/checks/hidden.sh"
SECRET = "the hidden answer"


def prepare_held_out(
    repo: Repo,
    acceptance: Callable[[dict[str, Any]], None] | None = None,
    carry_from: CarryFrom | None = None,
    held: Callable[[Path], None] | None = None,
) -> Path:
    """Prepare the held-out handoff from a real checkout, optionally altered, and leave the
    directory for the caller."""
    directory = repo.root / ".relay" / "handoffs" / "held"
    shutil.rmtree(directory, ignore_errors=True)
    shutil.copytree(HELD_OUT, directory, ignore=shutil.ignore_patterns("script.json"))
    if acceptance is not None:
        path = directory / "acceptance.json"
        checks = json.loads(path.read_text())
        acceptance(checks)
        path.write_text(json.dumps(checks))
    if held is not None:
        held(directory)
    (directory / "brief.md").write_text("# Goal\n\nDescribe reach in the API notes.\n")
    (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
    decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
    (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    prepared = prepare(directory, repo.root, carry_from=carry_from)
    assert prepared.ready, prepared.problems
    return directory


def submit_held_out(
    repo: Repo,
    store: LocalStore,
    acceptance: Callable[[dict[str, Any]], None] | None = None,
    at: datetime = T0,
    carry_from: CarryFrom | None = None,
    held: Callable[[Path], None] | None = None,
) -> str:
    """Prepare and submit the held-out handoff from a real checkout, optionally altered."""
    directory = prepare_held_out(repo, acceptance, carry_from, held)
    run_id = submit(directory, store, store, OWNER, at).run.run_id
    shutil.rmtree(directory)
    return run_id


class Watching(ScriptedWorker):
    """Plays the script and records everything the worker is given."""

    def __init__(self, commit: Callable[[Path, str], str]) -> None:
        super().__init__(SCRIPT, commit)
        self.trees: list[dict[str, bytes]] = []
        self.assignments: list[Assignment] = []

    def work(self, assignment: Assignment) -> TaskResult:
        self.assignments.append(assignment)
        files = {
            path.relative_to(assignment.tree).as_posix(): path.read_bytes()
            for path in assignment.tree.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(assignment.tree).parts
        }
        self.trees.append(files)
        return super().work(assignment)
