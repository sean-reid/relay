import re
import subprocess
import sys
import tomllib
from pathlib import Path

import deploy_changes
import pytest

SCRIPT = Path(deploy_changes.__file__)
ROOT = SCRIPT.parents[1]
NONE = {"dashboard": False, "api": False}


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (["README.md", "docs/x.md", ".github/workflows/ci.yml"], NONE),
        (["dashboard/src/main.ts"], NONE | {"dashboard": True}),
        (["scripts/deploy_dashboard.py"], NONE | {"dashboard": True}),
        (["packages/api/src/relay_api/app.py"], NONE | {"api": True}),
        (["packages/lifecycle/src/relay_lifecycle/handler.py"], NONE | {"api": True}),
        (["packages/notify/src/relay_notify/handler.py"], NONE | {"api": True}),
        (["packages/store/src/relay_store/s3.py"], NONE | {"api": True}),
        (["packages/domain/src/relay_domain/run.py"], NONE | {"api": True}),
        (["uv.lock"], NONE | {"api": True}),
        (["version.txt"], NONE | {"api": True}),
        (["version.txt.bak", "docs/version.txt"], NONE),
        (["pyproject.toml.orig", "dashboard.md", "packages/apix/a.py"], NONE),
        (["uv.lock.bak", "scripts/package-api.sh.orig", "scripts/deploy_api.pyc"], NONE),
        (["scripts/deploy_dashboard.py.bak", "dashboard-notes.md"], NONE),
        (["version.txt", ".release-please-manifest.json", "CHANGELOG.md"], NONE | {"api": True}),
        (["scripts/package-api.sh"], NONE | {"api": True}),
        (["scripts/deploy_api.py"], NONE | {"api": True}),
        (["packages/worker/src/relay_worker/loop.py"], NONE),
        (["packages/cli/src/relay_cli/main.py", "images/x"], NONE),
        (["infra/platform/api.tf"], NONE),
        (["infra/relay/api.tf"], NONE),
        (["dashboard/a.ts", "packages/api/b.py"], {"dashboard": True, "api": True}),
    ],
)
def test_needed(paths: list[str], expected: dict[str, bool]) -> None:
    assert deploy_changes.needed(paths) == expected


def run(stdin: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def test_prints_both_lines() -> None:
    result = run("dashboard/a.ts\n")
    assert result.stdout.splitlines() == ["dashboard=true", "api=false"]


def test_all_turns_both_on_for_no_paths() -> None:
    assert run("", "--all").stdout.splitlines() == ["dashboard=true", "api=true"]


def _workspace_dependencies(name: str, found: set[str]) -> set[str]:
    project = tomllib.loads((ROOT / "packages" / name / "pyproject.toml").read_text("utf-8"))
    for requirement in project["project"]["dependencies"]:
        match = re.match(r"relay-([a-z]+)\b", requirement)
        if match and match.group(1) not in found:
            found.add(match.group(1))
            _workspace_dependencies(match.group(1), found)
    return found


def test_the_api_prefixes_cover_every_package_the_zip_holds() -> None:
    script = (ROOT / "scripts" / "package-api.sh").read_text("utf-8")
    match = re.search(r"for package in ([a-z ]+); do", script)
    assert match
    built = set(match.group(1).split())
    assert (
        _workspace_dependencies("api", {"api"})
        | _workspace_dependencies("lifecycle", {"lifecycle"})
        | _workspace_dependencies("notify", {"notify"})
        == built
    )
    for package in built:
        assert f"packages/{package}/" in deploy_changes.PREFIXES["api"]


def test_an_unknown_argument_exits_2() -> None:
    assert run("", "--nope").returncode == 2


def test_every_package_in_the_zip_reads_the_version_file() -> None:
    script = (ROOT / "scripts" / "package-api.sh").read_text("utf-8")
    match = re.search(r"for package in ([a-z ]+); do", script)
    assert match
    for package in match.group(1).split():
        project = tomllib.loads((ROOT / "packages" / package / "pyproject.toml").read_text("utf-8"))
        assert project["tool"]["hatch"]["version"]["path"] == "../../version.txt"
    assert "version.txt" in deploy_changes.PREFIXES["api"]


def test_the_dashboard_build_does_not_read_the_version_file() -> None:
    assert "version.txt" not in deploy_changes.PREFIXES["dashboard"]
    for path in (ROOT / "dashboard").rglob("*"):
        parts = set(path.relative_to(ROOT).parts)
        if path.is_file() and not parts & {"node_modules", "dist", "playwright-report"}:
            assert "version.txt" not in path.read_text("utf-8", errors="ignore"), path
