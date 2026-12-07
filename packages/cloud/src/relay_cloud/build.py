"""The scripts the repository already has, run as child processes with the pinned environment."""

import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from relay_cloud.errors import CloudError

BUILD_SECONDS = 900
UPLOAD_SECONDS = 600
COUNTS = re.compile(r"(\d+) put, (\d+) skipped, (\d+) deleted")


def _run(args: list[str], cwd: Path, env: Mapping[str, str], what: str, seconds: int) -> str:
    try:
        done = subprocess.run(
            args,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=seconds,
            check=False,
            umask=0o022,
        )
    except subprocess.TimeoutExpired:
        raise CloudError(
            f"I stopped waiting after {seconds // 60} minutes while {what}. Run me again."
        ) from None
    except OSError as error:
        raise CloudError(f"I couldn't start {args[0]} while {what}: {error.strerror}.") from None
    if done.returncode:
        tail = "\n".join((done.stderr or done.stdout).strip().splitlines()[-6:])
        raise CloudError(f"{what.capitalize()} failed:\n{tail}\nFix that and run me again.")
    return done.stdout


def package_api(root: Path, env: Mapping[str, str], *, reuse: bool = False) -> Path:
    existing = root / "dist" / "relay-api.zip"
    if reuse and existing.is_file():
        return existing
    _run(
        [str(root / "scripts/package-api.sh")], root, env, "building the API package", BUILD_SECONDS
    )
    zip_path = root / "dist" / "relay-api.zip"
    if not zip_path.is_file():
        raise CloudError(f"The package script ran but {zip_path} is not there. Run me again.")
    return zip_path


def package_broker(root: Path, env: Mapping[str, str], *, reuse: bool = False) -> Path:
    existing = root / "dist" / "relay-broker.zip"
    if reuse and existing.is_file():
        return existing
    _run(
        [str(root / "scripts/package-broker.sh")],
        root,
        env,
        "building the token function's package",
        BUILD_SECONDS,
    )
    if not existing.is_file():
        raise CloudError(f"The package script ran but {existing} is not there. Run me again.")
    return existing


def build_dashboard(root: Path, env: Mapping[str, str], *, reuse: bool = False) -> Path:
    dashboard = root / "dashboard"
    if reuse and (dashboard / "dist" / "index.html").is_file():
        return dashboard / "dist"
    installed = dashboard / "node_modules" / ".package-lock.json"
    lock = dashboard / "package-lock.json"
    if not installed.is_file() or installed.stat().st_mtime < lock.stat().st_mtime:
        _run(["npm", "ci"], dashboard, env, "installing the dashboard's packages", BUILD_SECONDS)
    _run(["npm", "run", "build"], dashboard, env, "building the dashboard", BUILD_SECONDS)
    return dashboard / "dist"


def deploy_dashboard(
    root: Path, env: Mapping[str, str], outputs: Path, dist: Path, *, dry_run: bool
) -> tuple[int, int, int]:
    """Puts, skipped and deleted, as the script reports them."""
    args = [
        sys.executable,
        str(root / "scripts/deploy_dashboard.py"),
        "--outputs",
        str(outputs),
        "--dist",
        str(dist),
    ]
    if dry_run:
        args.append("--dry-run")
    what = "checking the dashboard upload" if dry_run else "uploading the dashboard"
    text = _run(args, root, env, what, UPLOAD_SECONDS)
    match = COUNTS.search(text)
    if match is None:
        raise CloudError("The dashboard upload printed no totals. Run me again.")
    puts, skipped, deleted = (int(g) for g in match.groups())
    return puts, skipped, deleted
