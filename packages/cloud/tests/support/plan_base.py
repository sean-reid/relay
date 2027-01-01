"""The earlier versions of relay that the plan and upgrade tests compare this checkout with."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from relay_cloud import build
from relay_cloud.aws import without_aws
from relay_cloud.checkout import Checkout
from stand_in_world import Released


def added_in(root: Path, path: str) -> list[str]:
    """The commits of the checkout's history, newest first, that added the file."""
    return subprocess.run(
        [
            *("git", "-C", str(root), "log", "--first-parent", "--no-renames"),
            *("--diff-filter=A", "--format=%H", "HEAD", "--", path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    ).stdout.split()


def base_commit(root: Path) -> str:
    """The commit before the one that gave infra/relay its versions.tf, from the history this
    checkout has. A squash merge puts that file in one commit whose parent is the same commit, so
    it stays the same after it. It fails when there is none, or when the history is too short to
    hold its parent, instead of comparing with nothing."""
    given = os.environ.get("RELAY_PLAN_BASE")
    if given:
        return given
    added = added_in(root, "infra/relay/versions.tf")
    if not added:
        pytest.fail("no commit in this checkout's history added infra/relay, so I have no base")
    parent = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", f"{added[-1]}^"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if parent.returncode:
        pytest.fail(f"{added[-1]} has no parent here: fetch the full history (fetch-depth: 0)")
    return parent.stdout.strip()


def move_commit(root: Path) -> str:
    """The commit that gave infra/platform its moved blocks: the files as the move left them,
    which later changes to the module do not touch."""
    added = added_in(root, "infra/platform/moved.tf")
    if not added:
        pytest.fail("no commit in this checkout's history added infra/platform/moved.tf")
    return added[-1]


def unpack(root: Path, destination: Path, base: str) -> Released:
    """The version at `base`, cloned as its own checkout at that commit, with the packages built
    here, to make an install the way that version made it."""
    env = without_aws(os.environ)
    build.package_api(Checkout(root), env, reuse=True)
    Checkout(root).dashboard(env, reuse=True)
    cloned = subprocess.run(
        ["git", "clone", "-q", "--no-checkout", str(root), str(destination)],
        capture_output=True,
        timeout=120,
        check=False,
    )
    found = cloned.returncode == 0 and (
        subprocess.run(
            ["git", "-C", str(destination), "checkout", "-q", base],
            capture_output=True,
            timeout=120,
            check=False,
        ).returncode
        == 0
    )
    if not found:
        if os.environ.get("RELAY_REQUIRE_TOFU") == "1":
            pytest.fail(f"{base} is not in this checkout, so there is no earlier version to run")
        pytest.skip(f"{base} is not in this checkout")
    (destination / "dist").mkdir()
    shutil.copy2(root / "dist" / "relay-api.zip", destination / "dist" / "relay-api.zip")
    (destination / "dashboard" / "dist").symlink_to(root / "dashboard" / "dist")
    main = destination / "packages" / "cloud" / "tests" / "support" / "stand_in_main.py"
    return Released(main, {"PYTHONPATH": str(destination / "packages" / "cloud" / "src")})
