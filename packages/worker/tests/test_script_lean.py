"""relay-worker --script over the real Lean image: scripted proofs, the real acceptance path."""

import copy
import hashlib
import json
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from lean_image import builder
from lean_support import HANDOFF, OWNER, PROOF_FILE, TRUSTED, candidate
from sandbox_fixtures import leftovers, named_leftovers
from slice_support import init_repo

from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.lean_container import LeanContainers
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore
from relay_worker.main import main
from relay_worker.scripted_attempts import STARTED

pytestmark = [pytest.mark.docker, pytest.mark.lean_image, pytest.mark.lean_mathlib]

SECOND_TASK = "even-add-again"
SECOND_FILE = "Proofs/EvenAddAgain.lean"
SECOND_TARGET = "trusted/EvenAddAgain.lean"
CHECKS = ("builds", "statement", "axioms", "kernel")


@pytest.fixture
def containers(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, int]]:
    """How often the build container and the verify container ran, through the real methods."""
    seen = {"build": 0, "verify": 0}
    build, verify = LeanContainers._build, LeanContainers._verify

    def counting_build(self: LeanContainers, *args: Any, **kwargs: Any) -> Any:
        seen["build"] += 1
        return build(self, *args, **kwargs)

    def counting_verify(self: LeanContainers, *args: Any, **kwargs: Any) -> Any:
        seen["verify"] += 1
        return verify(self, *args, **kwargs)

    monkeypatch.setattr("relay_worker.run.build_image", builder())
    monkeypatch.setattr(LeanContainers, "_build", counting_build)
    monkeypatch.setattr(LeanContainers, "_verify", counting_verify)
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY", raising=False)
    yield seen
    assert [*leftovers(), *named_leftovers()] == []


def submit_proofs(tmp_path: Path, store: LocalStore, *, tasks: int, attempts: int) -> str:
    """The lean-proof handoff over a checkout whose proof files are the statement with a sorry,
    with a second task and its four checks when `tasks` is 2."""
    repo = init_repo(tmp_path / "project")
    trusted = TRUSTED.read_text(encoding="utf-8")
    repo.write(PROOF_FILE, trusted)
    if tasks == 2:
        repo.write(SECOND_FILE, trusted)
    repo.commit("add the statements")
    directory = repo.root / ".relay" / "handoffs" / "lean"
    shutil.copytree(HANDOFF, directory)
    (directory / "brief.md").write_text("# Goal\n\nProve even_add_even.\n")
    (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
    decision = {"id": "statement", "summary": "Keep the statement.", "status": "decided"}
    (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    run = yaml.safe_load((directory / "run.yaml").read_text())
    checks = json.loads((directory / "acceptance.json").read_text())
    run["execution"]["max_semantic_attempts_per_task"] = attempts
    if tasks == 2:
        second = copy.deepcopy(run["tasks"][0])
        second.update(
            id=SECOND_TASK,
            goal=f"Prove even_add_even in {SECOND_FILE}.",
            writable_paths=[SECOND_FILE],
            trusted_target=SECOND_TARGET,
            acceptance_checks=[f"again-{name}" for name in CHECKS],
        )
        run["tasks"].append(second)
        for definition in copy.deepcopy(checks["checks"]):
            definition["id"] = definition["id"].replace("proof-", "again-")
            definition["proof_file"] = SECOND_FILE
            if "target" in definition:
                definition["target"] = SECOND_TARGET
                definition["held_out"] = "heldout/again"
                definition["target_sha256"] = hashlib.sha256(trusted.encode()).hexdigest()
            checks["checks"].append(definition)
        held = directory / "heldout/again/trusted"
        held.mkdir(parents=True)
        (held / "EvenAddAgain.lean").write_text(trusted)
    (directory / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))
    (directory / "acceptance.json").write_text(json.dumps(checks))
    prepared = prepare(directory, repo.root)
    assert prepared.ready, prepared.problems
    run_id = submit(directory, store, store, OWNER, datetime.now(UTC)).run.run_id
    shutil.rmtree(directory)
    return run_id


def script_of(tmp_path: Path, proofs: dict[str, list[str]]) -> str:
    """A script file whose tasks write the named candidates, one per attempt."""
    files = {"even-add": PROOF_FILE, SECOND_TASK: SECOND_FILE}
    tasks = {
        task: [
            {"write": {files[task]: candidate(name)}, "summary": f"prove it with {name}"}
            for name in names
        ]
        for task, names in proofs.items()
    }
    path = tmp_path / "script.json"
    path.write_text(json.dumps({"tasks": tasks}))
    return str(path)


def carry(store: LocalStore, run_id: str, script: str) -> int:
    argv = ["run", run_id, "--store", str(store.root), "--month-limit-usd", "50"]
    return main([*argv, "--script", script])


def verdicts(store: LocalStore, run_id: str, task: str) -> list[list[tuple[str, CheckOutcome]]]:
    return [
        [(check.check_id, check.outcome) for check in attempt.checks]
        for attempt in store.attempts(run_id, task)
    ]


def test_two_proof_tasks_with_honest_scripts_are_accepted_through_both_containers(
    store: LocalStore,
    tmp_path: Path,
    containers: dict[str, int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = submit_proofs(tmp_path, store, tasks=2, attempts=1)
    script = script_of(tmp_path, {"even-add": ["honest"], SECOND_TASK: ["honest"]})
    assert carry(store, run_id, script) == 0
    assert STARTED in capsys.readouterr().err
    assert store.run(run_id).state is RunState.PUBLISHING
    for task in ("even-add", SECOND_TASK):
        (attempt,) = store.attempts(run_id, task)
        assert attempt.state is AttemptState.ACCEPTED
        assert {check.outcome for check in attempt.checks} == {CheckOutcome.PASSED}
        assert len(attempt.checks) == 4
    assert containers["build"] >= 2
    assert containers["verify"] >= 2
    evidence = (store.scratch.run_directory(run_id) / "evidence").rglob("*.json")
    records = [json.loads(path.read_text()) for path in evidence]
    assert len(records) == 2
    assert {(r["model"], r["ledger_nanos"], r["held_nanos"]) for r in records} == {
        ("scripted", 0, 0)
    }


@pytest.mark.parametrize(
    ("proof", "failed"),
    [("native_decide", "proof-axioms"), ("sorry_helper", "proof-axioms")],
    ids=["native_decide", "sorry"],
)
def test_a_step_that_cheats_ends_its_task_failed_with_the_verdict(
    store: LocalStore,
    tmp_path: Path,
    containers: dict[str, int],
    proof: str,
    failed: str,
) -> None:
    run_id = submit_proofs(tmp_path, store, tasks=1, attempts=1)
    assert carry(store, run_id, script_of(tmp_path, {"even-add": [proof]})) == 1
    assert store.run(run_id).state is RunState.FAILED
    (task,) = store.tasks(run_id)
    assert task.state is TaskState.FAILED
    (attempt,) = store.attempts(run_id, "even-add")
    assert attempt.state is AttemptState.REJECTED
    outcomes = dict(verdicts(store, run_id, "even-add")[0])
    assert outcomes["proof-builds"] is CheckOutcome.PASSED
    assert outcomes[failed] is CheckOutcome.FAILED
