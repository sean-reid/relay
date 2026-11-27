from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from slice_support import Clock, Submit, planting, scripted, states

from bundle_fixture import seam
from relay_controller.local import carry
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

RESERVED_FILES = {
    ".github/workflows/ci.yml": "name: ci\n",
    ".githooks/pre-commit": "#!/bin/sh\n",
    "CHANGELOG.md": "# Changelog\n",
    "docs/AGENTS.md": "rules\n",
    ".claude/settings.json": "{}\n",
}


def writable_everywhere(run: dict[str, Any]) -> None:
    run["tasks"][0]["writable_paths"] = ["**"]


def edit(path: str) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        (tree / path).write_text("edited\n")

    return plant


def add(path: str) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text("added\n")

    return plant


def delete(path: str) -> Callable[[Path], None]:
    return lambda tree: (tree / path).unlink()


@pytest.fixture
def reserved_repo(repo: Repo) -> Repo:
    for path, text in RESERVED_FILES.items():
        repo.write(path, text)
    repo.commit("add files the owner keeps")
    return repo


def refusal(store: LocalStore, run_id: str) -> str:
    first, *_ = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks == ()
    return first.detail


@pytest.mark.parametrize(
    ("plant", "path"),
    [
        (edit(".github/workflows/ci.yml"), ".github/workflows/ci.yml"),
        (edit("docs/AGENTS.md"), "docs/AGENTS.md"),
        (edit("CHANGELOG.md"), "CHANGELOG.md"),
        (add(".githooks/commit-msg"), ".githooks/commit-msg"),
        (add("CLAUDE.md"), "CLAUDE.md"),
        (add("src/deep/CLAUDE.md"), "src/deep/CLAUDE.md"),
        (add("AGENTS.md"), "AGENTS.md"),
        (add(".github/dependabot.yml"), ".github/dependabot.yml"),
        (add("release-please-config.json"), "release-please-config.json"),
        (add(".release-please-manifest.json"), ".release-please-manifest.json"),
        (add("CLAUDE.local.md"), "CLAUDE.local.md"),
        (delete(".claude/settings.json"), ".claude/settings.json"),
        (delete("docs/AGENTS.md"), "docs/AGENTS.md"),
        (delete(".githooks/pre-commit"), ".githooks/pre-commit"),
    ],
)
def test_a_candidate_touching_a_reserved_path_is_refused(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    reserved_repo: Repo,
    plant: Callable[[Path], None],
    path: str,
) -> None:
    run_id = submit_slice(manifest=writable_everywhere)
    run = carry(*seam(store)[:3], run_id, planting(api=plant), clock)
    assert run.state is RunState.INCOMPLETE
    assert refusal(store, run_id) == f"{path} is reserved: no candidate may change it"


def test_a_case_variant_of_a_reserved_path_is_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, reserved_repo: Repo
) -> None:
    run_id = submit_slice(manifest=writable_everywhere)
    carry(*seam(store)[:3], run_id, planting(api=add("Notes/agents.MD")), clock)
    assert refusal(store, run_id) == "Notes/agents.MD is reserved: no candidate may change it"


def test_a_candidate_that_leaves_the_reserved_paths_alone_passes(
    store: LocalStore, submit_slice: Submit, clock: Clock, reserved_repo: Repo
) -> None:
    run_id = submit_slice(manifest=writable_everywhere)
    run = carry(*seam(store)[:3], run_id, scripted(), clock)
    assert run.state is RunState.PUBLISHING
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}


def test_the_combined_check_refuses_a_branch_that_changed_a_reserved_path(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    reserved_repo: Repo,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import relay_controller.verify

    monkeypatch.setattr(relay_controller.verify, "reserved_problems", lambda paths: [])
    run_id = submit_slice(manifest=writable_everywhere)

    def plant(tree: Path) -> None:
        (tree / "CHANGELOG.md").write_text("edited\n")
        (tree / "src" / "api.txt").write_text("reach\n")

    run = carry(*seam(store)[:3], run_id, planting(api=plant), clock)
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}
    assert run.state is RunState.FAILED
    assert store.events(run_id)[-1].rationale == (
        "the combined candidate changed protected paths: "
        "CHANGELOG.md is reserved: no candidate may change it"
    )


@pytest.mark.parametrize("name", [".github", ".githooks", ".claude"])
def test_a_new_plain_file_with_a_reserved_directory_name_is_refused(
    store: LocalStore, submit_slice: Submit, clock: Clock, name: str
) -> None:
    run_id = submit_slice(manifest=writable_everywhere)
    carry(*seam(store)[:3], run_id, planting(api=add(name)), clock)
    assert refusal(store, run_id) == f"{name} is reserved: no candidate may change it"
