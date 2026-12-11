"""`language: shell` in a spec: the environment, the default protected paths, and nothing else."""

import re
from pathlib import Path
from typing import Any

import pytest
from ops_handoff import SPEC, ops_repo, write_spec
from pydantic import TypeAdapter
from test_init import manifest_of
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.init_files import OPS_FILES, WORKFLOWS, ops_protected
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.identifiers import RelativeGlob, glob_covers
from relay_domain.loading import load_json
from repo_fixture import Repo

OPS = "ops@1"


def checks_of(out: Path) -> dict[str, dict[str, Any]]:
    found = load_json((out / "acceptance.json").read_text())["checks"]
    return {item["id"]: item for item in found}


def writes(data: dict[str, Any]) -> None:
    data["tasks"][0]["writable_paths"] = ["bin/**", ".github/workflows/**"]


@pytest.fixture
def ops(repo: Repo) -> Repo:
    return ops_repo(repo)


def test_a_shell_task_and_its_checks_run_in_ops_and_prepare_accepts_it(
    ops: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec"), out, ops.root)
    assert made.problems == []
    assert prepare(out, ops.root).ready
    assert manifest_of(out).tasks[0].environment == OPS
    checks = checks_of(out)
    assert {item["environment"] for item in checks.values()} == {OPS}
    assert sorted(checks) == ["audit", "format", "lint", "unit", "workflows"]


def test_the_defaults_cover_the_tests_the_tool_configuration_and_the_workflows(
    ops: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec"), out, ops.root)
    wanted = [*OPS_FILES, WORKFLOWS]
    assert all(item["protected_paths"] == wanted for item in checks_of(out).values())
    assert any("init used" in warning and "test/**" in warning for warning in made.warnings)


def test_a_task_that_may_write_workflows_leaves_them_open(ops: Repo, tmp_path: Path) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec", writes), out, ops.root)
    assert made.problems == []
    for item in checks_of(out).values():
        assert item["protected_paths"] == list(OPS_FILES)
    assert not any("blocks" in warning for warning in made.warnings)


def test_a_task_that_may_write_one_workflow_leaves_the_directory_open(
    ops: Repo, tmp_path: Path
) -> None:
    def one(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["bin/**", ".github/workflows/lint.yml"]

    made = initialize(write_spec(tmp_path / "spec", one), tmp_path / "handoff", ops.root)
    assert made.problems == []
    assert WORKFLOWS not in checks_of(tmp_path / "handoff")["audit"]["protected_paths"]


def test_a_check_that_no_workflow_writing_task_names_keeps_them_closed(
    ops: Repo, tmp_path: Path
) -> None:
    def split(data: dict[str, Any]) -> None:
        task = data["tasks"][0]
        data["tasks"].append(
            {
                **task,
                "id": "ci",
                "writable_paths": ["lib/**", ".github/workflows/**"],
                "checks": ["audit"],
            }
        )
        task["checks"] = ["lint", "format", "unit", "workflows"]

    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec", split), out, ops.root)
    checks = checks_of(out)
    assert WORKFLOWS in checks["lint"]["protected_paths"]
    assert WORKFLOWS not in checks["audit"]["protected_paths"]
    assert made.problems == []


def test_a_commit_with_a_tests_directory_protects_it(repo: Repo, tmp_path: Path) -> None:
    repo.write("tests/extra.bats", "@test x { true; }\n")
    out = tmp_path / "handoff"
    initialize(write_spec(tmp_path / "spec"), out, ops_repo(repo).root)
    assert "tests/**" in checks_of(out)["unit"]["protected_paths"]


def test_a_task_whose_every_writable_path_is_protected_is_refused(
    ops: Repo, tmp_path: Path
) -> None:
    def only_tests(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["test/**"]

    made = initialize(write_spec(tmp_path / "spec", only_tests), tmp_path / "handoff", ops.root)
    assert any("every attempt would be refused" in problem for problem in made.problems)


def test_stated_protected_paths_replace_the_defaults(ops: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][2]["protected_paths"] = ["test/**"]

    out = tmp_path / "handoff"
    assert initialize(write_spec(tmp_path / "spec", state), out, ops.root).problems == []
    checks = checks_of(out)
    assert checks["unit"]["protected_paths"] == ["test/**"]
    assert checks["lint"]["protected_paths"] == [*OPS_FILES, WORKFLOWS]


def test_without_language_the_same_spec_runs_in_the_shell_environment(
    ops: Repo, tmp_path: Path
) -> None:
    def drop(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    out = tmp_path / "handoff"
    assert initialize(write_spec(tmp_path / "spec", drop), out, ops.root).problems == []
    assert manifest_of(out).tasks[0].environment == "shell@project"
    assert {item["environment"] for item in checks_of(out).values()} == {"shell@project"}


def test_a_check_named_by_a_shell_task_and_a_task_in_another_language_is_refused(
    ops: Repo, tmp_path: Path
) -> None:
    def mix(data: dict[str, Any]) -> None:
        other = {**SPEC["tasks"][0], "id": "other", "language": "go", "writable_paths": ["x/**"]}
        data["tasks"].append(other)

    made = initialize(write_spec(tmp_path / "spec", mix), tmp_path / "handoff", ops.root)
    assert "check lint is named by tasks of different languages" in " ".join(made.problems)


def test_the_default_patterns_cover_the_tests_and_workflows_and_nothing_a_task_builds() -> None:
    patterns = ops_protected(frozenset(), writes_workflows=False)
    for path in ("test/a.bats", "x/y/a.bats", ".github/workflows/ci.yml", ".shellcheckrc"):
        assert any(glob_covers(pattern, path) for pattern in patterns), path
    for path in ("bin/greet.sh", "scripts/build.sh", ".github/dependabot.yml"):
        assert not any(glob_covers(pattern, path) for pattern in patterns), path
    for pattern in patterns:
        TypeAdapter(RelativeGlob).validate_python(pattern)


def test_the_help_states_the_shell_defaults_and_what_they_leave_open() -> None:
    plain = " ".join(
        re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output).split()
    )
    assert "A code task with language: shell runs in ops@1" in plain
    assert "*.bats files at any depth, test/**" in plain
    assert ".github/workflows/** unless a writable path" in plain
    assert "Inline shellcheck directives are not covered" in plain
    assert "impostor-commit, ref-confusion, known-vulnerable-actions" in plain
    assert "A check outside a Go, Rust, TypeScript or shell task" in plain
