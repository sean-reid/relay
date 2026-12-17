"""`language: lean@4.37.0`: its environment, and the toolchain pin each Lean environment accepts."""

from pathlib import Path
from typing import Any

import pytest
from test_init import manifest_of, write_spec
from test_init import origin as origin
from test_init_lean_code import LEAN, SPEC, checks_of
from test_init_lean_code import lean as lean
from test_init_lean_code import write_spec as lean_spec

from relay_cli.init import initialize
from relay_cli.init_files import LEAN_FILES
from relay_cli.init_spec import read_spec
from relay_domain.environments import LEAN_CORE
from repo_fixture import Repo

PIN = "leanprover/lean4:v{}\n"


def versioned(version: str | None) -> Any:
    def change(data: dict[str, Any]) -> None:
        data["tasks"][0]["language"] = "lean" if version is None else f"lean@{version}"

    return change


def init_with(lean: Repo, tmp_path: Path, version: str | None, pin: str | None) -> Any:
    if pin is not None:
        lean.write("lean-toolchain", PIN.format(pin))
        lean.commit("pin the toolchain")
    return initialize(lean_spec(tmp_path / "spec", versioned(version)), tmp_path / "out", lean.root)


def test_a_task_naming_the_new_version_runs_in_the_new_environment(
    lean: Repo, tmp_path: Path
) -> None:
    made = init_with(lean, tmp_path, "4.37.0", None)
    assert made.problems == []
    assert manifest_of(tmp_path / "out").tasks[0].environment == LEAN_CORE
    assert {item["environment"] for item in checks_of(tmp_path / "out").values()} == {LEAN_CORE}


def test_the_new_environment_protects_what_the_other_one_does(lean: Repo, tmp_path: Path) -> None:
    init_with(lean, tmp_path, "4.37.0", None)
    found = [item["protected_paths"] for item in checks_of(tmp_path / "out").values()]
    assert found == [list(LEAN_FILES)] * len(found)


@pytest.mark.parametrize("version", [None, "4.36.0"])
def test_lean_without_the_new_version_stays_where_it_was(
    lean: Repo, tmp_path: Path, version: str | None
) -> None:
    init_with(lean, tmp_path, version, None)
    assert manifest_of(tmp_path / "out").tasks[0].environment == LEAN


@pytest.mark.parametrize(
    ("version", "pin", "other"),
    [("4.37.0", "4.36.0", LEAN), (None, "4.37.0", LEAN_CORE), ("4.36.0", "4.37.0", LEAN_CORE)],
)
def test_a_pin_is_refused_by_the_environment_that_does_not_run_it_naming_the_one_that_does(
    lean: Repo, tmp_path: Path, version: str | None, pin: str, other: str
) -> None:
    made = init_with(lean, tmp_path, version, pin)
    assert not made.written
    (problem,) = made.problems
    assert f"lean-toolchain pins Lean {pin}" in problem
    assert f"; {other} has Lean {pin}" in problem


@pytest.mark.parametrize(("version", "pin"), [("4.37.0", "4.37.0"), (None, "4.36.0")])
def test_a_pin_the_environment_runs_is_admitted(
    lean: Repo, tmp_path: Path, version: str | None, pin: str
) -> None:
    made = init_with(lean, tmp_path, version, pin)
    assert made.problems == []
    assert made.written


def test_a_pin_no_environment_runs_is_refused_without_naming_one(
    lean: Repo, tmp_path: Path
) -> None:
    made = init_with(lean, tmp_path, "4.37.0", "4.35.0")
    (problem,) = made.problems
    assert problem.endswith(f"{LEAN_CORE} has Lean 4.37.0")
    assert ";" not in problem


def test_a_proof_task_cannot_name_the_new_version(origin: Repo, tmp_path: Path) -> None:
    proof = {
        "id": "even-add",
        "kind": "lean_proof",
        "proof_file": "Proofs/EvenAdd.lean",
        "theorem": "even_add_even",
        "language": "lean@4.37.0",
    }
    spec = write_spec(tmp_path / "spec", tasks=[proof], checks=[])
    parsed, problems = read_spec(spec)
    assert parsed is None
    assert "language lean@4.37.0 belongs to a code task; a proof runs in lean@4.36.0" in problems[0]


def test_the_versions_relay_has_are_named_when_one_is_missing(lean: Repo, tmp_path: Path) -> None:
    spec = lean_spec(tmp_path / "spec", versioned("4.38.0"))
    parsed, problems = read_spec(spec)
    assert parsed is None
    assert "relay has lean@4.36.0, lean@4.37.0" in problems[0]


def test_a_check_of_another_task_in_the_other_lean_environment_is_not_mixed(
    lean: Repo, tmp_path: Path
) -> None:
    def mix(data: dict[str, Any]) -> None:
        data["tasks"][0]["language"] = "lean@4.37.0"
        other = {**SPEC["tasks"][0], "id": "other", "language": "lean", "writable_paths": ["x/**"]}
        data["tasks"].append(other)

    made = initialize(lean_spec(tmp_path / "spec", mix), tmp_path / "out", lean.root)
    assert "check unit is named by tasks of different languages" in " ".join(made.problems)
