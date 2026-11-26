import json
from importlib.metadata import version
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[3]
PACKAGES = sorted(path.name for path in (ROOT / "packages").iterdir() if path.is_dir())


def test_every_package_is_covered() -> None:
    assert PACKAGES == ["cli", "controller", "domain", "gateway", "routing", "store", "worker"]


@pytest.mark.parametrize("package", PACKAGES)
def test_package_version_matches_release_manifest(package: str) -> None:
    released = json.loads((ROOT / ".release-please-manifest.json").read_text())["."]
    assert version(f"relay-{package}") == released


def test_version_file_matches_release_manifest() -> None:
    released = json.loads((ROOT / ".release-please-manifest.json").read_text())["."]
    assert (ROOT / "version.txt").read_text().strip() == released
