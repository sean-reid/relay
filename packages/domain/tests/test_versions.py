import json
import tomllib
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).parents[3]
PACKAGES = sorted(path.parent.name for path in (ROOT / "packages").glob("*/pyproject.toml"))
RELEASED = json.loads((ROOT / ".release-please-manifest.json").read_text())["."]
# packages/relay holds the `relay` command, so relay-<folder> would read relay-relay.
NAMED_APART = {"relay": "relay-app"}


def load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = tomllib.loads(path.read_text())
    return data


def test_packages_are_found() -> None:
    assert PACKAGES


def test_version_file_matches_release_manifest() -> None:
    assert (ROOT / "version.txt").read_text().strip() == RELEASED


def test_root_reads_version_from_version_file() -> None:
    data = load(ROOT / "pyproject.toml")
    assert "version" not in data["project"]
    assert data["project"]["dynamic"] == ["version"]
    assert data["build-system"]["build-backend"] == "hatchling.build"
    assert data["tool"]["hatch"]["version"]["path"] == "version.txt"


@pytest.mark.parametrize("package", PACKAGES)
def test_package_reads_version_from_version_file(package: str) -> None:
    data = load(ROOT / "packages" / package / "pyproject.toml")
    assert "version" not in data["project"]
    assert data["project"]["dynamic"] == ["version"]
    assert data["tool"]["hatch"]["version"]["path"] == "../../version.txt"


@pytest.mark.parametrize("package", PACKAGES)
def test_installed_version_matches_release_manifest(package: str) -> None:
    name = NAMED_APART.get(package, f"relay-{package}")
    assert load(ROOT / "packages" / package / "pyproject.toml")["project"]["name"] == name
    assert version(name) == RELEASED
