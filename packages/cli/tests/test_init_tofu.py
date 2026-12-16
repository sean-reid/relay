"""`language: tofu` in a spec: the environment, the default protected paths, and nothing else."""

import re
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter
from test_init import manifest_of
from tofu_handoff import SPEC, tofu_repo, write_spec
from typer.testing import CliRunner

from relay_cli.init import initialize
from relay_cli.init_files import tofu_protected
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_domain.identifiers import RelativeGlob, glob_covers
from relay_domain.loading import load_json
from repo_fixture import Repo

TOFU = "tofu@1"
DEFAULTS = [
    "**/*.tftest.hcl",
    "**/*.tftest.json",
    "**/*.tofutest.hcl",
    "**/*.tofutest.json",
    "**/tests/**",
    "**/override.tf",
    "**/override.tf.json",
    "**/override.tofu",
    "**/override.tofu.json",
    "**/*_override.tf",
    "**/*_override.tf.json",
    "**/*_override.tofu",
    "**/*_override.tofu.json",
    "**/.tflint.hcl",
    "**/.tflint.json",
    "**/.trivy.y*ml",
    "**/trivy.y*ml",
    "**/.trivyignore*",
    "**/.terraform.lock.hcl",
    "**/.tofu-mirror/**",
]


def checks_of(out: Path) -> dict[str, dict[str, Any]]:
    found = load_json((out / "acceptance.json").read_text())["checks"]
    return {item["id"]: item for item in found}


@pytest.fixture
def tofu(repo: Repo) -> Repo:
    return tofu_repo(repo)


def test_a_tofu_task_and_its_checks_run_in_tofu_and_prepare_accepts_it(
    tofu: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec"), out, tofu.root)
    assert made.problems == []
    assert prepare(out, tofu.root).ready
    assert manifest_of(out).tasks[0].environment == TOFU
    checks = checks_of(out)
    assert {item["environment"] for item in checks.values()} == {TOFU}
    assert sorted(checks) == ["format", "lint", "policy", "unit", "validate"]


def test_the_defaults_cover_the_tests_the_tool_configuration_and_the_lock(
    tofu: Repo, tmp_path: Path
) -> None:
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec"), out, tofu.root)
    assert all(item["protected_paths"] == DEFAULTS for item in checks_of(out).values())
    assert any("init used" in warning and "**/*.tftest.hcl" in warning for warning in made.warnings)


def test_a_broad_grant_still_leaves_the_tests_and_the_lock_protected(
    tofu: Repo, tmp_path: Path
) -> None:
    def broad(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["*.tf", "**"]

    out = tmp_path / "handoff"
    initialize(write_spec(tmp_path / "spec", broad), out, tofu.root)
    for item in checks_of(out).values():
        assert "**/*.tftest.hcl" in item["protected_paths"]
        assert "**/.terraform.lock.hcl" in item["protected_paths"]


def test_a_task_whose_every_writable_path_is_protected_is_refused(
    tofu: Repo, tmp_path: Path
) -> None:
    def only_tests(data: dict[str, Any]) -> None:
        data["tasks"][0]["writable_paths"] = ["**/*.tftest.hcl"]

    made = initialize(write_spec(tmp_path / "spec", only_tests), tmp_path / "handoff", tofu.root)
    assert any("every attempt would be refused" in problem for problem in made.problems)


def test_stated_protected_paths_replace_the_defaults(tofu: Repo, tmp_path: Path) -> None:
    def state(data: dict[str, Any]) -> None:
        data["checks"][2]["protected_paths"] = ["**/*.tftest.hcl"]

    out = tmp_path / "handoff"
    assert initialize(write_spec(tmp_path / "spec", state), out, tofu.root).problems == []
    checks = checks_of(out)
    assert checks["unit"]["protected_paths"] == ["**/*.tftest.hcl"]
    assert checks["lint"]["protected_paths"] == DEFAULTS


def test_without_language_the_same_spec_runs_in_the_shell_environment(
    tofu: Repo, tmp_path: Path
) -> None:
    def drop(data: dict[str, Any]) -> None:
        del data["tasks"][0]["language"]

    out = tmp_path / "handoff"
    assert initialize(write_spec(tmp_path / "spec", drop), out, tofu.root).problems == []
    assert manifest_of(out).tasks[0].environment == "shell@project"
    assert {item["environment"] for item in checks_of(out).values()} == {"shell@project"}


def test_a_check_named_by_a_tofu_task_and_a_task_in_another_language_is_refused(
    tofu: Repo, tmp_path: Path
) -> None:
    def mix(data: dict[str, Any]) -> None:
        other = {**SPEC["tasks"][0], "id": "other", "language": "go", "writable_paths": ["x/**"]}
        data["tasks"].append(other)

    made = initialize(write_spec(tmp_path / "spec", mix), tmp_path / "handoff", tofu.root)
    assert "check format is named by tasks of different languages" in " ".join(made.problems)


def test_the_default_patterns_cover_what_the_checks_are_judged_by_and_no_module_file() -> None:
    patterns = tofu_protected()
    for path in (
        "tests/a.tftest.hcl",
        "main.tftest.hcl",
        "modules/net/tests/setup/main.tf",
        "a.tofutest.hcl",
        "tests/b.tofutest.json",
        "x.tftest.json",
        "override.tf",
        "modules/net/override.tofu.json",
        "net_override.tf",
        "modules/net/db_override.tofu",
        ".tflint.hcl",
        "modules/net/.tflint.hcl",
        ".trivy.yaml",
        "trivy.yml",
        ".trivyignore",
        ".trivyignore.yaml",
        ".terraform.lock.hcl",
        "modules/net/.terraform.lock.hcl",
        ".tofu-mirror/registry.opentofu.org/hashicorp/null/index.json",
    ):
        assert any(glob_covers(pattern, path) for pattern in patterns), path
    for path in (
        "main.tf",
        "modules/net/vpc.tf",
        "variables.tf",
        "outputs.tf",
        "overrides.tf",
        "README.md",
    ):
        assert not any(glob_covers(pattern, path) for pattern in patterns), path
    for pattern in patterns:
        TypeAdapter(RelativeGlob).validate_python(pattern)


def test_the_help_states_the_tofu_defaults_and_what_they_leave_open() -> None:
    plain = " ".join(
        re.sub(r"\x1b\[[0-9;]*m", "", CliRunner().invoke(app, ["init", "--help"]).output).split()
    )
    assert "A code task with language: tofu runs in tofu@1" in plain
    assert "*.tftest.hcl and *.tofutest.hcl with their .json forms, tests/** directories" in plain
    assert ".terraform.lock.hcl and .tofu-mirror/** at any depth" in plain
    assert "Inline tflint-ignore and trivy:ignore comments are not covered" in plain
    assert "checked against the lock's h1 and zh hashes" in plain
    assert "a committed .tofu-mirror is used as it is instead" in plain
    assert "override and *_override files in .tf and .tofu" in plain
    assert "tofu init -backend=false -input=false first" in plain
    assert "A check outside a Go, Rust, TypeScript, shell, tofu or Lean task" in plain
