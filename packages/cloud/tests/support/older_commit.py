"""An earlier commit of this repository, cloned beside the checkout and run with its own code."""

import os
import subprocess
from pathlib import Path

import pytest

from stand_in_world import Released


def git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, timeout=300
    )
    return done.stdout.strip()


def clone_at(root: Path, destination: Path, commit: str) -> Released:
    """A checkout of the commit in its own directory, run with its own code."""
    try:
        subprocess.run(
            ["git", "clone", "-q", "--no-checkout", str(root), str(destination)],
            check=True,
            capture_output=True,
            timeout=300,
        )
        git(destination, "checkout", "-q", commit)
    except subprocess.CalledProcessError:
        if os.environ.get("RELAY_REQUIRE_TOFU") == "1":
            pytest.fail(f"{commit} is not in this checkout, so there is no earlier version to run")
        pytest.skip(f"{commit} is not in this checkout")
    main = destination / "packages" / "cloud" / "tests" / "support" / "stand_in_main.py"
    return Released(main, {"PYTHONPATH": str(destination / "packages" / "cloud" / "src")})
