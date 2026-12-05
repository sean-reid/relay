"""A candidate that makes a directory its own Go module, through the real sandbox and scope check."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from go_handoff import go_handoff, go_repo
from go_support import go_box as go_box

from relay_cli.source import write_bundle
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.verify import scope_problems
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from repo_fixture import Repo

pytestmark = pytest.mark.docker

BROKEN = "package main\n\nfunc lines(words []string) []string { return nil }\n\nfunc main() {}\n"


def test_a_candidate_that_adds_a_nested_go_mod_is_refused_though_the_sandbox_would_pass_it(
    go_box: DockerSandbox, repo: Repo, tmp_path: Path
) -> None:
    go_repo(repo)
    _, handoff = go_handoff(tmp_path, repo)
    base = handoff.commit
    repo.git("update-ref", f"refs/relay/checkpoints/{base}", base)
    bundle = tmp_path / "source.bundle"
    write_bundle(repo.root, base, bundle)
    workspace = Workspace(tmp_path / "ws", datetime(2026, 1, 2, tzinfo=UTC))
    workspace.import_bundle(bundle, base)
    tree = workspace.checkout(base, "attempt")
    (tree / "cmd" / "shout" / "main.go").write_text(BROKEN)
    (tree / "cmd" / "shout" / "go.mod").write_text("module example.test/shout\n\ngo 1.27\n")
    candidate = workspace.commit_all(tree, "hide the broken command in its own module")

    unit = next(item for item in handoff.acceptance.checks if item.id == "unit")
    record = run_check(unit, tree, candidate, tmp_path / "run", "evidence", ContainerRunner(go_box))
    assert record.outcome is CheckOutcome.PASSED

    task = handoff.manifest.tasks[0]
    problems = scope_problems(workspace, task, base, candidate, handoff.acceptance.checks)
    assert "cmd/shout/go.mod is protected by check unit" in problems
