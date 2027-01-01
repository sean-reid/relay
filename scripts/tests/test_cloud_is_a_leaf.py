"""Nothing outside the cloud package but ci_changes.LEAF_IMPORTER depends on it, so a change that touches only the cloud files
(ci_changes.LEAF) cannot change what the other jobs report."""

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from shard_proof import ids_for

import ci_changes

ROOT = Path(__file__).resolve().parents[2]
NAMES = ("relay_cloud", "packages/cloud")
MENTIONS = {
    ".github/workflows/ci.yml",
    "pyproject.toml",
    "scripts/build_dist.py",
    "scripts/ci_changes.py",
    "scripts/ci_timings.json",
    "scripts/tests/test_build_dist.py",
    "scripts/tests/test_ci_changes.py",
    "scripts/tests/test_ci_endpoint_lists.py",
    "scripts/tests/test_cloud_is_a_leaf.py",
    "uv.lock",
}
IMPORT = re.compile(r"^\s*(?:from|import)\s+relay_cloud\b", re.MULTILINE)


def tracked() -> list[str]:
    listing = subprocess.run(
        ["git", "-c", "core.quotePath=false", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [path for path in listing.splitlines() if path and (ROOT / path).is_file()]


def outside() -> list[str]:
    apart = (*ci_changes.LEAF, ci_changes.LEAF_IMPORTER)
    return [path for path in tracked() if not path.startswith(apart)]


def test_every_leaf_path_exists() -> None:
    for path in ci_changes.LEAF:
        assert (ROOT / path).exists(), path


def test_no_file_outside_the_leaf_imports_the_cloud_package() -> None:
    importing = [path for path in outside() if path.endswith(".py") and IMPORT.search(_text(path))]
    assert importing == []


def requirements(pyproject: dict[str, Any]) -> list[str]:
    """Every requirement a pyproject names: dependencies, each extra's, each group's."""
    project = pyproject.get("project", {})
    found = [*project.get("dependencies", [])]
    for extra in project.get("optional-dependencies", {}).values():
        found.extend(extra)
    for group in pyproject.get("dependency-groups", {}).values():
        found.extend(item for item in group if isinstance(item, str))
    return found


def test_no_other_package_declares_the_cloud_package_as_a_dependency() -> None:
    declaring = []
    for pyproject in sorted((ROOT / "packages").glob("*/pyproject.toml")):
        if pyproject.parent in (ROOT / "packages/cloud", ROOT / ci_changes.LEAF_IMPORTER):
            continue
        needs = requirements(tomllib.loads(pyproject.read_text("utf-8")))
        if any(re.match(r"relay[-_]cloud\b", need) for need in needs):
            declaring.append(pyproject.parent.name)
    assert declaring == []


def test_the_requirements_of_a_pyproject_include_extras_and_groups() -> None:
    parsed = tomllib.loads(
        '[project]\ndependencies = ["a"]\n[project.optional-dependencies]\nx = ["relay-cloud"]\n'
        '[dependency-groups]\ndev = ["b", {include-group = "other"}]\n'
    )
    assert requirements(parsed) == ["a", "relay-cloud", "b"]


def test_no_module_of_the_cloud_test_support_folder_is_named_in_another_pythonpath_folder() -> None:
    folders = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["pytest"][
        "ini_options"
    ]["pythonpath"]
    own = "packages/cloud/tests/support"
    assert own in folders

    def names(folder: str) -> set[str]:
        return {path.stem for path in (ROOT / folder).iterdir() if path.suffix == ".py"} | {
            path.name for path in (ROOT / folder).iterdir() if path.is_dir()
        } - {"__pycache__"}

    clashing = {folder: names(own) & names(folder) for folder in folders if folder != own}
    assert {folder: found for folder, found in clashing.items() if found} == {}


def test_no_file_outside_the_leaf_names_its_files_but_the_ones_that_route_the_jobs() -> None:
    naming = [
        path
        for path in outside()
        if path not in MENTIONS and any(name in _text(path) for name in NAMES)
    ]
    assert naming == [], (
        "a file outside packages/cloud names it, so a change there can change this file's "
        "tests: put the file in ci_changes.LEAF, or in MENTIONS if it only names a path"
    )


def test_no_cloud_test_needs_docker() -> None:
    assert ids_for(["-m", "docker", "packages/cloud"]) == []


def test_no_test_of_the_leaf_importer_needs_docker() -> None:
    assert ids_for(["-m", "docker", ci_changes.LEAF_IMPORTER]) == []


def _text(path: str) -> str:
    try:
        return (ROOT / path).read_text("utf-8")
    except UnicodeDecodeError:
        return ""
