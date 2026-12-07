"""A proof that lifts the compiler's limits is refused before any container starts."""

import re
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from lean_fake import FakeSandbox, built, make_plan, make_tree, make_trusted, runner_for
from lean_fake import Script as FakeScript
from lean_support import PROOF_FILE, candidate, submit_lean_proof

from bundle_fixture import seam
from relay_controller.container_start import Finished
from relay_controller.environments import note_of
from relay_controller.lean_container import LeanContainers
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.lean_limits import CEILINGS, MAX_PROOF_BYTES
from relay_domain.results import TaskResult
from relay_domain.states import AttemptState, FailureCategory
from relay_store.local import LocalStore
from repo_fixture import Repo

LIFTED = "set_option maxHeartbeats 0 in\n"
THEOREM = "theorem t : True := trivial\n"


class Recording(ScriptedWorker):
    def __init__(self, script: Script, workspace: Workspace) -> None:
        super().__init__(script, workspace.commit_all)
        self.assignments: list[Assignment] = []

    def work(self, assignment: Assignment) -> TaskResult:
        self.assignments.append(assignment)
        return super().work(assignment)


class Spying(FakeSandbox):
    """Keeps the text of each proof a build container was given."""

    def __init__(self, build: FakeScript) -> None:
        super().__init__(build)
        self.proofs: list[str] = []

    def run_finished(self, argv: list[str], tree: Path, **kwargs: Any) -> Finished:
        if "Proof.lean" in kwargs["files"]:
            self.proofs.append(kwargs["files"]["Proof.lean"].read_text())
        return super().run_finished(argv, tree, **kwargs)


def build_of(root: Path, proof: str, sandbox: FakeSandbox) -> tuple[Path | None, str]:
    root.mkdir(parents=True, exist_ok=True)
    tree = make_tree(root)
    (tree / "Proofs/A.lean").write_text(proof)
    work = root / "work"
    work.mkdir(exist_ok=True)
    containers = LeanContainers(sandbox)  # type: ignore[arg-type]
    export, step = containers.build(make_plan(), tree, make_trusted(root), work, work / "build.log")
    return export, step.detail


def test_a_refused_proof_ends_the_build_as_the_candidates_failure_without_a_container(
    tmp_path: Path,
) -> None:
    sandbox = FakeSandbox(built())
    export, detail = build_of(tmp_path, LIFTED + THEOREM, sandbox)
    assert export is None
    assert detail == (
        "Proofs/A.lean line 1: set_option maxHeartbeats 0 removes the limit; "
        "the most a proof may set is 4000000"
    )
    assert sandbox.calls == []


def test_a_proof_at_every_limit_reaches_the_container(tmp_path: Path) -> None:
    lines = "".join(f"set_option {name} {value} in\n" for name, value in CEILINGS.items())
    sandbox = FakeSandbox(built())
    export, _ = build_of(tmp_path, lines + THEOREM, sandbox)
    assert export is not None
    assert [call["step"] for call in sandbox.calls] == ["build"]


def test_a_proof_over_the_size_limit_is_refused_with_its_size(tmp_path: Path) -> None:
    sandbox = FakeSandbox(built())
    _, detail = build_of(tmp_path, "-" * (MAX_PROOF_BYTES + 1), sandbox)
    assert detail == f"the proof file is {MAX_PROOF_BYTES + 1} bytes, over the limit of 1048576"
    assert sandbox.calls == []


def test_the_numbers_the_worker_is_told_are_the_numbers_the_check_enforces(
    tmp_path: Path,
) -> None:
    told = note_of("lean@4.36.0")
    sentence = told[told.index("A proof is refused") :]
    assert str(MAX_PROOF_BYTES) in sentence
    for name, ceiling in CEILINGS.items():
        (stated,) = re.findall(
            rf"(?<![.\w]){re.escape(name)} to (?:0 or )?more than (\d+)", sentence
        )
        assert int(stated) == ceiling
        at = f"set_option {name} {stated} in\n{THEOREM}"
        over = f"set_option {name} {int(stated) + 1} in\n{THEOREM}"
        assert build_of(tmp_path / f"{name}-at", at, FakeSandbox(built()))[0] is not None
        assert build_of(tmp_path / f"{name}-over", over, FakeSandbox(built()))[0] is None


def test_a_refused_candidate_starts_no_container_fails_the_attempt_and_is_told_to_the_next(
    store: LocalStore, repo: Repo, clock: Callable[[], datetime]
) -> None:
    sandbox = Spying(built())
    run_id = submit_lean_proof(repo, store)
    script = Script(
        tasks={
            "even-add": (
                Step(write={PROOF_FILE: LIFTED + candidate("honest")}),
                Step(write={PROOF_FILE: candidate("honest")}),
            )
        }
    )
    made: list[Recording] = []

    def make(workspace: Workspace) -> Recording:
        made.append(Recording(script, workspace))
        return made[0]

    carry(*seam(store), run_id, make, clock, runner=runner_for(sandbox), scripted=True)
    first, second = store.attempts(run_id, "even-add")
    assert first.state is AttemptState.REJECTED
    assert first.failure_category not in (None, FailureCategory.INFRASTRUCTURE)
    build = next(c for c in first.checks if c.check_id == "proof-builds")
    assert build.outcome is CheckOutcome.FAILED
    assert build.detail.startswith(f"{PROOF_FILE} line 1: set_option maxHeartbeats 0 ")
    told = [line for entry in made[0].assignments[1].feedback for line in entry.lines]
    assert build.detail in told
    assert second.state is AttemptState.ACCEPTED
    assert sandbox.proofs
    assert not any("maxHeartbeats" in proof for proof in sandbox.proofs)
