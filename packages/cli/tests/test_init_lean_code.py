"""`language: lean` in a spec: the environment, the default protected paths, and nothing else."""

import copy
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import TypeAdapter
from test_init import manifest_of
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.init_files import LEAN_FILES, lean_protected
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.identifiers import RelativeGlob, glob_covers
from relay_domain.loading import load_json
from repo_fixture import Repo

LEAN = "lean@4.36.0"
SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "checks": [
        {
            "id": "unit",
            "argv": ["relay-lean-test", "tests/DefsTest.lean"],
            "timeout_seconds": 600,
        },
        {"id": "compile", "argv": ["relay-lean-compile", "Lib/Defs.lean"], "timeout_seconds": 600},
    ],
    "tasks": [
        {
            "id": "defs",
            "kind": "code",
            "language": "lean",
            "goal": "Make double pass its tests.",
            "writable_paths": ["Lib/**"],
            "checks": ["unit", "compile"],
        }
    ],
}


def checks_of(out: Path) -> dict[str, dict[str, Any]]:
    found = load_json((out / "acceptance.json").read_text())["checks"]
    return {item["id"]: item for item in found}


def write_spec(directory: Path, change: Any = None) -> Path:
    directory.mkdir(parents=True)
    (directory / "brief.md").write_text("# Goal\n\nMake the checks pass.\n")
    spec = copy.deepcopy(SPEC)
    if change is not None:
        change(spec)
    path = directory / "spec.yaml"
    path.write_text(yaml.safe_dump(spec, sort_keys=False))
    return path


@pytest.fixture
def lean(repo: Repo) -> Repo:
    repo.write("Lib/Defs.lean", "def double (n : Nat) : Nat := n\n")
    repo.write(
        "tests/DefsTest.lean",
        'import RelayTest\nimport Lib.Defs\nopen RelayTest\n\ntest "doubles" := expectEq (double 2) 4\n',
    )
    repo.commit("add the project")
    return repo


def test_a_lean_code_task_and_its_checks_run_in_the_lean_environment(
    lean: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec"), out, lean.root)
    assert made.problems == []
    assert prepare(out, lean.root).ready
    assert manifest_of(out).tasks[0].environment == LEAN
    assert {item["environment"] for item in checks_of(out).values()} == {LEAN}


def test_the_defaults_cover_the_test_files_and_the_lake_configuration(
    lean: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec"), out, lean.root)
    assert all(item["protected_paths"] == list(LEAN_FILES) for item in checks_of(out).values())
    assert any("init used" in warning and "**/*Test.lean" in warning for warning in made.warnings)


def test_a_broad_grant_still_leaves_the_tests_protected(lean: Repo, tmp_path: Path) -> None:
    def broad(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["Lib/**", "**"]

    out = tmp_path / "handoff"
    initialize(write_spec(tmp_path / "spec", broad), out, lean.root)
    for item in checks_of(out).values():
        assert "**/tests/**" in item["protected_paths"]


def test_a_task_whose_every_writable_path_is_protected_is_refused(
    lean: Repo, tmp_path: Path
) -> None:
    def only_tests(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["**/*Test.lean"]

    made = initialize(write_spec(tmp_path / "spec", only_tests), tmp_path / "handoff", lean.root)
    assert any("every attempt would be refused" in problem for problem in made.problems)


def test_stated_protected_paths_replace_the_defaults(lean: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][0]["protected_paths"] = ["tests/**"]

    out = tmp_path / "handoff"
    assert initialize(write_spec(tmp_path / "spec", state), out, lean.root).problems == []
    checks = checks_of(out)
    assert checks["unit"]["protected_paths"] == ["tests/**"]
    assert checks["compile"]["protected_paths"] == list(LEAN_FILES)


def test_without_language_the_same_spec_runs_in_the_shell_environment(
    lean: Repo, tmp_path: Path
) -> None:
    def drop(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    out = tmp_path / "handoff"
    initialize(write_spec(tmp_path / "spec", drop), out, lean.root)
    assert manifest_of(out).tasks[0].environment == "shell@project"


def test_a_check_named_by_a_lean_task_and_a_task_in_another_language_is_refused(
    lean: Repo, tmp_path: Path
) -> None:
    def mix(data: dict[str, Any]) -> None:
        other = {**SPEC["tasks"][0], "id": "other", "language": "go", "writable_paths": ["x/**"]}
        data["tasks"].append(other)

    made = initialize(write_spec(tmp_path / "spec", mix), tmp_path / "handoff", lean.root)
    assert "check unit is named by tasks of different languages" in " ".join(made.problems)


def test_the_default_patterns_cover_test_files_at_any_depth_and_no_project_module() -> None:
    patterns = lean_protected()
    for path in (
        "tests/Defs.lean",
        "pkg/tests/deep/Defs.lean",
        "test/A.lean",
        "DefsTest.lean",
        "Lib/DefsTests.lean",
        "lakefile.lean",
        "RelayTest.lean",
        "pkg/RelayTest/Extra.lean",
        "pkg/lakefile.toml",
        "lake-manifest.json",
        "lean-toolchain",
    ):
        assert any(glob_covers(pattern, path) for pattern in patterns), path
    for path in ("Lib/Defs.lean", "Lib/Testing.lean", "Main.lean", "README.md"):
        assert not any(glob_covers(pattern, path) for pattern in patterns), path
    for pattern in patterns:
        TypeAdapter(RelativeGlob).validate_python(pattern)


def test_the_help_says_how_a_lean_code_task_writes_and_runs_its_tests() -> None:
    plain = " ".join(
        re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output).split()
    )
    assert "A code task with language: lean runs in lean@4.36.0" in plain
    assert 'test "name" := body, or test "name" in MetaM := body' in plain
    assert "relay-lean-test FILE..." in plain
    assert "*Test.lean and *Tests.lean files" in plain
    assert "node --test or relay-lean-test check with no complete test report fails" in plain
