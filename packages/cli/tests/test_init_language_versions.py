"""`language: name@version` and the repository's pin, through init over a real git repository."""

from pathlib import Path
from typing import Any

import pytest
from test_init import manifest_of, task, write_spec

from relay_cli.init import initialize
from relay_cli.init_spec import read_spec
from relay_domain.loading import load_json
from repo_fixture import Repo

CHECK = {"id": "has-reach", "argv": ["true"], "timeout_seconds": 30}
TOML = '[toolchain]\nchannel = "{}"\n'
PYPROJECT = '[project]\nname = "toy"\nversion = "0.1.0"\nrequires-python = "{}"\n'

CASES: dict[str, dict[str, Any]] = {
    "lean": {
        "file": "lean-toolchain",
        "environment": "lean@4.36.0",
        "match": "leanprover/lean4:v4.36.0\n",
        "mismatch": "leanprover/lean4:v4.35.0\n",
        "pinned": "Lean 4.35.0",
        "garbled": "\n",
    },
    "rust": {
        "file": "rust-toolchain.toml",
        "environment": "rust@1.100",
        "match": TOML.format("1.85.0"),
        "mismatch": TOML.format("nightly"),
        "pinned": "Rust nightly",
        "garbled": "[toolchain]\n",
    },
    "go": {
        "file": "go.mod",
        "environment": "go@1.27",
        "match": "module example.com/toy\n\ngo 1.22\n",
        "mismatch": "module example.com/toy\n\ngo 1.28\n",
        "pinned": "Go 1.28",
        "garbled": "module example.com/toy\n",
    },
    "typescript": {
        "file": "package.json",
        "environment": "node@26",
        "match": '{"name": "toy", "engines": {"node": ">=20"}}\n',
        "mismatch": '{"name": "toy", "engines": {"node": "^20 || ^22"}}\n',
        "pinned": "Node ^20 || ^22",
        "garbled": '{"engines": {"node": 20}}\n',
    },
    "shell@project": {
        "file": "pyproject.toml",
        "environment": "shell@project",
        "match": PYPROJECT.format(">=3.10"),
        "mismatch": PYPROJECT.format(">=3.13"),
        "pinned": "Python >=3.13",
        "garbled": "[project\n",
    },
}


@pytest.fixture
def origin(repo: Repo) -> Repo:
    repo.git("remote", "set-url", "origin", "git@github.com:acme/project.git")
    return repo


def language_of(case: str) -> str | None:
    return None if case == "shell@project" else case


def init_for(tmp_path: Path, repo: Repo, case: str) -> tuple[Path, Any]:
    fields: dict[str, Any] = {} if language_of(case) is None else {"language": language_of(case)}
    out = tmp_path / "handoff"
    spec = write_spec(tmp_path / "spec", tasks=[task(**fields)], checks=[CHECK])
    return out, initialize(spec, out, repo.root)


@pytest.mark.parametrize("case", CASES)
def test_a_pin_the_sandbox_runs_changes_nothing(origin: Repo, tmp_path: Path, case: str) -> None:
    origin.write(CASES[case]["file"], CASES[case]["match"])
    origin.commit("pin the toolchain")
    out, result = init_for(tmp_path, origin, case)
    assert result.problems == []
    assert not any("could not be read" in line for line in result.warnings)
    assert manifest_of(out).tasks[0].environment == CASES[case]["environment"]


@pytest.mark.parametrize("case", CASES)
def test_a_commit_with_no_pin_changes_nothing(origin: Repo, tmp_path: Path, case: str) -> None:
    out, result = init_for(tmp_path, origin, case)
    assert result.problems == []
    assert manifest_of(out).tasks[0].environment == CASES[case]["environment"]


@pytest.mark.parametrize("case", CASES)
def test_a_pin_the_sandbox_does_not_run_is_refused_with_the_file_and_both_versions(
    origin: Repo, tmp_path: Path, case: str
) -> None:
    sample = CASES[case]
    origin.write(sample["file"], sample["mismatch"])
    origin.commit("pin the toolchain")
    out, result = init_for(tmp_path, origin, case)
    version = sample["environment"].partition("@")[2]
    assert not result.written
    assert not out.exists()
    assert len(result.problems) == 1
    line = result.problems[0]
    assert sample["file"] in line
    assert sample["pinned"] in line
    assert sample["environment"] in line
    assert version in line or case == "shell@project"


@pytest.mark.parametrize("case", CASES)
def test_a_pin_that_cannot_be_read_is_a_warning(origin: Repo, tmp_path: Path, case: str) -> None:
    origin.write(CASES[case]["file"], CASES[case]["garbled"])
    origin.commit("pin the toolchain")
    _, result = init_for(tmp_path, origin, case)
    assert result.problems == []
    assert result.written
    assert any(
        CASES[case]["file"] in line and "could not be read" in line for line in result.warnings
    )


def test_the_pin_is_read_from_the_commit_not_the_working_copy(origin: Repo, tmp_path: Path) -> None:
    origin.write("go.mod", "module example.com/toy\n\ngo 1.22\n")
    origin.commit("pin go")
    origin.write("go.mod", "module example.com/toy\n\ngo 1.30\n")
    _, result = init_for(tmp_path, origin, "go")
    assert result.problems == []
    origin.git("checkout", "--", "go.mod")
    origin.write("go.mod", "module example.com/toy\n\ngo 1.30\n")
    origin.commit("bump go")
    _, result = init_for(tmp_path / "again", origin, "go")
    assert any("go.mod pins Go 1.30" in line for line in result.problems)


def test_rust_reads_the_extensionless_toolchain_file(origin: Repo, tmp_path: Path) -> None:
    origin.write("rust-toolchain", "nightly-2024-05-01\n")
    origin.commit("pin rust")
    _, result = init_for(tmp_path, origin, "rust")
    assert any("rust-toolchain pins Rust nightly-2024-05-01" in line for line in result.problems)


def test_tasks_sharing_an_environment_are_named_in_one_refusal(
    origin: Repo, tmp_path: Path
) -> None:
    origin.write("go.mod", "module example.com/toy\n\ngo 1.28\n")
    origin.commit("pin go")
    spec = write_spec(
        tmp_path / "spec",
        tasks=[task("api", language="go"), task("cli", language="go")],
        checks=[CHECK],
    )
    result = initialize(spec, tmp_path / "handoff", origin.root)
    assert len(result.problems) == 1
    assert "tasks api, cli: go.mod" in result.problems[0]


@pytest.mark.parametrize(
    ("language", "environment"),
    [
        ("rust", "rust@1.100"),
        ("rust@1.100", "rust@1.100"),
        ("lean@4.36.0", "lean@4.36.0"),
        ("go@1.27", "go@1.27"),
        ("typescript@26", "node@26"),
        ("shell@1", "ops@1"),
    ],
)
def test_a_versioned_language_resolves_to_the_environment_init_records(
    origin: Repo, tmp_path: Path, language: str, environment: str
) -> None:
    spec = write_spec(tmp_path / "spec", tasks=[task(language=language)], checks=[CHECK])
    out = tmp_path / "handoff"
    result = initialize(spec, out, origin.root)
    assert result.problems == []
    assert manifest_of(out).tasks[0].environment == environment
    checks = load_json((out / "acceptance.json").read_text())["checks"]
    assert {check["environment"] for check in checks} == {environment}


@pytest.mark.parametrize(
    ("language", "have"),
    [
        ("rust@1.2", "rust@1.100"),
        ("lean@4.35.0", "lean@4.36.0"),
        ("typescript@20", "typescript@26"),
    ],
)
def test_a_version_with_no_environment_is_refused_naming_the_versions_relay_has(
    origin: Repo, tmp_path: Path, language: str, have: str
) -> None:
    spec = write_spec(tmp_path / "spec", tasks=[task(language=language)], checks=[CHECK])
    parsed, problems = read_spec(spec)
    assert parsed is None
    assert f"language {language} has no environment; relay has {have}" in problems[0]
    result = initialize(spec, tmp_path / "handoff", origin.root)
    assert result.problems == problems
    assert not result.written
