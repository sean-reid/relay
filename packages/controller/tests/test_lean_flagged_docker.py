"""A sorry or axiom `relay-lean-test` flags is judged by verify against the paths the attempt
changed, through a real git workspace, the real runner and the real Lean image."""

import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in

from relay_cli.source import write_bundle
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.prove_handoff import Handoff
from relay_controller.recheck import recheck
from relay_controller.verify import verify
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.environments import LEAN
from relay_domain.opening import OpenedAttempt
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState
from relay_domain.tasks import AttemptRecord
from repo_fixture import Repo

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

TESTS = (
    "import RelayTest\nimport Lib.Defs\nimport Lib.Stub\n\nopen RelayTest\n\n"
    'test "double doubles" := expectEq (double 2) 4\n'
)
SPEC = {
    "brief": "brief.md",
    "checks": [
        {"id": "unit", "argv": ["relay-lean-test", "tests/Defs.lean"], "timeout_seconds": 600}
    ],
    "tasks": [
        {
            "id": "lib",
            "kind": "code",
            "language": "lean",
            "goal": "Make double double.",
            "writable_paths": ["Lib/**"],
            "checks": ["unit"],
        }
    ],
}
RUN = "run-00000001"
STUB = "theorem pending : 1 = 2 := sorry\n"


@dataclass
class Attempt:
    workspace: Workspace
    handoff: Handoff
    base: str
    commit: str
    bundle: Path


def attempted(sandboxes: Sandboxes, repo: Repo, tmp_path: Path, edits: dict[str, str]) -> Attempt:
    """A repo whose Lib/Stub.lean has a committed sorry, a handoff over it, and an attempt that
    writes `edits` over it, committed in a real workspace."""
    sandboxes.ready([LEAN])
    repo.write("Lib/Defs.lean", "def double (n : Nat) : Nat := n + 1\n")
    repo.write("Lib/Stub.lean", STUB)
    repo.write("tests/Defs.lean", TESTS)
    repo.commit("add the project")
    empty = tmp_path / "empty"
    empty.mkdir()
    spec = write_spec_in(tmp_path / "spec", SPEC, empty)
    handoff = handoff_of(tmp_path / "handoff", repo, spec)[1]
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    source = tmp_path / "source.bundle"
    write_bundle(repo.root, base, source)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(source, base)
    tree = workspace.checkout(base, "attempt")
    for name, text in edits.items():
        (tree / name).write_text(text)
    commit = workspace.commit_all(tree, "attempt")
    git = ["git", "--git-dir", str(workspace.repo)]
    subprocess.run([*git, "update-ref", "refs/heads/attempt", commit], check=True)
    bundle = tmp_path / "attempt.bundle"
    subprocess.run(
        [*git, "bundle", "create", "--quiet", str(bundle), "refs/heads/attempt"], check=True
    )
    return Attempt(workspace, handoff, base, commit, bundle)


def verified(sandboxes: Sandboxes, found: Attempt, tmp_path: Path) -> tuple[CheckOutcome, str]:
    """The verdict on the attempt's one check, as verify gives it."""
    verdict = verify(
        found.workspace,
        found.handoff.manifest.tasks[0],
        found.base,
        found.commit,
        found.handoff.acceptance.checks,
        "verified",
        tmp_path / "run",
        "evidence",
        found.handoff.acceptance.checks,
        ContainerRunner(sandboxes),
        held_out=found.handoff.held_out,
    )
    (record,) = verdict.checks
    return record.outcome, record.detail


def rechecked(
    sandboxes: Sandboxes, found: Attempt, monkeypatch: pytest.MonkeyPatch
) -> tuple[CheckOutcome, str]:
    """The verdict on the attempt's one check, as recheck gives it in the sandbox the tests use."""
    monkeypatch.setattr("relay_controller.recheck.container_sandboxes", lambda _labels: sandboxes)
    task = found.handoff.manifest.tasks[0]
    when = datetime(2026, 1, 2, tzinfo=UTC)
    result = TaskResult(
        status=ResultStatus.CANDIDATE,
        summary="done",
        candidate_commit=found.commit,
        artifacts=(),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context="none",
    )
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id=task.id,
        attempt_id="a1",
        number=1,
        input_revision="0" * 64,
        state=AttemptState.ACCEPTED,
        version=0,
        holder="worker",
        fencing_token=1,
        base_commit=found.base,
        result=result,
        updated_at=when,
    )
    opened = OpenedAttempt(
        run_id=RUN,
        repository="octo-org/example",
        source_commit=found.base,
        task=task,
        attempt=attempt,
        checks=found.handoff.acceptance.checks,
    )
    done = recheck(opened, "unit", found.bundle, lambda _line: None)
    return done.record.outcome, done.record.detail


KEEPS_THE_SORRY = {
    "Lib/Defs.lean": "def double (n : Nat) : Nat := n + n\n",
    "Lib/Stub.lean": STUB + "def extra := 1\n",
}
LEAVES_IT_ALONE = {"Lib/Defs.lean": "def double (n : Nat) : Nat := n + n\n"}


def test_verify_passes_a_committed_sorry_in_a_writable_module_the_attempt_left_alone(
    lean_sandboxes: Sandboxes, repo: Repo, tmp_path: Path
) -> None:
    found = attempted(lean_sandboxes, repo, tmp_path, LEAVES_IT_ALONE)
    assert verified(lean_sandboxes, found, tmp_path)[0] is CheckOutcome.PASSED


def test_verify_fails_the_same_module_when_the_attempt_edits_it_and_keeps_the_sorry(
    lean_sandboxes: Sandboxes, repo: Repo, tmp_path: Path
) -> None:
    found = attempted(lean_sandboxes, repo, tmp_path, KEEPS_THE_SORRY)
    outcome, detail = verified(lean_sandboxes, found, tmp_path)
    assert outcome is CheckOutcome.FAILED
    assert "Lib/Stub.lean uses sorry" in detail


def test_recheck_judges_the_same_two_attempts_the_same_way(
    lean_sandboxes: Sandboxes, repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = attempted(lean_sandboxes, repo, tmp_path, KEEPS_THE_SORRY)
    outcome, detail = rechecked(lean_sandboxes, found, monkeypatch)
    assert outcome is CheckOutcome.FAILED
    assert "Lib/Stub.lean uses sorry" in detail
