"""The repository's scripts, run as child processes with the pinned environment."""

import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

from relay_cloud.errors import CloudError
from relay_cloud.source import Source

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


def _package(source: Source, env: Mapping[str, str], name: str, what: str, *, reuse: bool) -> Path:
    zip_path = source.dist / f"relay-{name}.zip"
    if reuse and zip_path.is_file():
        return zip_path
    script = str(source.scripts / f"package-{name}.sh")
    _run([script], source.root, source.script_env(env), what, BUILD_SECONDS)
    if not zip_path.is_file():
        raise CloudError(f"The package script ran but {zip_path} is not there. Run me again.")
    return zip_path


def package_api(source: Source, env: Mapping[str, str], *, reuse: bool = False) -> Path:
    return _package(source, env, "api", "building the API package", reuse=reuse)


def package_broker(source: Source, env: Mapping[str, str], *, reuse: bool = False) -> Path:
    what = "building the token function's package"
    return _package(source, env, "broker", what, reuse=reuse)


def dashboard_from_source(root: Path, env: Mapping[str, str], *, reuse: bool = False) -> Path:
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
    source: Source, env: Mapping[str, str], outputs: Path, dist: Path, *, dry_run: bool
) -> tuple[int, int, int]:
    """Puts, skipped and deleted, as the script reports them."""
    args = [
        sys.executable,
        str(source.scripts / "deploy_dashboard.py"),
        "--outputs",
        str(outputs),
        "--dist",
        str(dist),
    ]
    if dry_run:
        args.append("--dry-run")
    what = "checking the dashboard upload" if dry_run else "uploading the dashboard"
    text = _run(args, source.root, env, what, UPLOAD_SECONDS)
    match = COUNTS.search(text)
    if match is None:
        raise CloudError("The dashboard upload printed no totals. Run me again.")
    puts, skipped, deleted = (int(g) for g in match.groups())
    return puts, skipped, deleted
