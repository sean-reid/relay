from pathlib import Path
from typing import Any

import pytest
from enduring_support import go
from question_support import Ticking
from rust_handoff import ASSERTION_STUB, rust_handoff, rust_repo
from slice_support import Submit

from relay_controller.check_result import Executed
from relay_controller.checks import LOCAL
from relay_controller.prove import prove
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.states import RunState
from relay_store.local import LocalStore
from repo_fixture import Repo


class Watching:
    """Runs checks locally, or answers `answer`, and notes every tree it was handed."""

    isolated = False

    def __init__(self, answer: Executed | None = None) -> None:
        self.answer = answer
        self.trees: list[Path] = []

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        self.trees.append(tree)
        if self.answer is None:
            return LOCAL.execute(definition, tree, log)
        log.touch()
        return self.answer


@pytest.fixture
def exports(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    found: list[Path] = []
    real = Workspace.export

    def export(self: Workspace, commit: str, name: str) -> Path:
        path = real(self, commit, name)
        found.append(path)
        return path

    monkeypatch.setattr(Workspace, "export", export)
    return found


def test_the_combined_candidates_checks_run_in_copies_of_its_export(
    store: LocalStore, submit_slice: Submit, exports: list[Path]
) -> None:
    run_id = submit_slice()
    runner = Watching()
    assert go(store, run_id, Ticking(), runner=runner).state is RunState.PUBLISHING
    combined = [tree for tree in runner.trees if tree.name.startswith("relay-combined-")]
    assert combined
    assert not set(combined) & set(exports)
    assert {tree.parent for tree in combined} <= {export.parent for export in exports}


def test_proves_checks_run_in_copies_of_its_export(
    repo: Repo, tmp_path: Path, exports: list[Path]
) -> None:
    _, handoff = rust_handoff(tmp_path, rust_repo(repo, ASSERTION_STUB))
    runner = Watching(Executed(CheckOutcome.FAILED, 101, "exited with status 101"))
    prove(handoff, tmp_path / "scratch", runner)
    assert len(runner.trees) == 2
    assert not set(runner.trees) & set(exports)
    assert {tree.parent for tree in runner.trees} <= {export.parent for export in exports}
