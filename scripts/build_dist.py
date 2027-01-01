"""Build the one wheel a release carries: every workspace member, the images, the skill and what
a cloud deploy is made from.

    python3 scripts/build_dist.py [--out DIR] [--dashboard DIR]

The dependencies and commands are the union of the members'. Only files git tracks are packed,
apart from the built dashboard, which `npm run build` in dashboard/ has to have made.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# The member whose name and description the wheel takes: it holds the `relay` command.
FRONT = "packages/relay"
# Where each data folder goes inside the wheel.
DATA = {"images": "relay_controller/_images", "skills/handoff": "relay_cli/_skills/handoff"}
# What `relay cloud` deploys from, laid out under here as the repository lays it out.
DEPLOY = "relay_cloud/_deploy"
TREE = f"{DEPLOY}/tree"
INFRA = ("infra/bootstrap", "infra/platform", "infra/relay")
DEPLOY_FILES = (
    "pyproject.toml",
    "uv.lock",
    "version.txt",
    "scripts/package-api.sh",
    "scripts/package-broker.sh",
    "scripts/deploy_api.py",
    "scripts/deploy_dashboard.py",
)
DASHBOARD_FILES = ("index.html", "sw.js", "manifest.webmanifest")
# The dashboard sources a build reads.
DASHBOARD_INPUTS = (
    "index.html",
    "package.json",
    "package-lock.json",
    "vite.config.ts",
    "src",
    "public",
)


def members(root: Path) -> list[tuple[Path, dict[str, Any]]]:
    return [
        (path.parent, tomllib.loads(path.read_text("utf-8"))["project"])
        for path in sorted(root.glob("packages/*/pyproject.toml"))
    ]


def _name(requirement: str) -> str:
    found = re.match(r"[A-Za-z0-9._-]+", requirement)
    if found is None:
        raise ValueError(f"not a requirement: {requirement!r}")
    return found.group().lower().replace("_", "-").replace(".", "-")


def project(root: Path) -> dict[str, Any]:
    """The wheel's project table."""
    found = members(root)
    own = {table["name"] for _, table in found}
    needs: set[str] = set()
    scripts: dict[str, str] = {}
    for _, table in found:
        for group in (table["dependencies"], *table.get("optional-dependencies", {}).values()):
            needs.update(need for need in group if _name(need) not in own)
        for command, target in table.get("scripts", {}).items():
            if scripts.setdefault(command, target) != target:
                raise ValueError(f"two members name a command {command}")
    front = next(table for folder, table in found if folder == root / FRONT)
    return {
        "name": front["name"],
        "version": (root / "version.txt").read_text("utf-8").strip(),
        "description": front["description"],
        "requires-python": front["requires-python"],
        "license": front["license"]["text"],
        "dependencies": sorted(needs),
        "scripts": dict(sorted(scripts.items())),
    }


def tracked(root: Path, *paths: str) -> list[str]:
    listing = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", *paths],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [name for name in listing.split("\0") if name]


def _copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=check
    )


def provenance(root: Path) -> dict[str, Any]:
    """What the wheel records about the commit it was built from, so an installed relay can say
    what it deploys and refuse to move AWS backwards without git or GitHub."""
    number = (root / "version.txt").read_text("utf-8").strip()
    commit = _git(root, "rev-parse", "HEAD").stdout.strip()
    released = f"v{number}" in _git(root, "tag", "--points-at", "HEAD").stdout.split()
    on_main = _git(
        root, "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main", check=False
    )
    listing = _git(
        root,
        "for-each-ref",
        "--merged",
        "HEAD",
        "--format=%(refname:short) %(objectname) %(*objectname)",
        "refs/tags",
    ).stdout
    return {
        "version": number if released else f"{number}+g{commit[:12]}",
        "commit": commit,
        "published": released or on_main.returncode == 0,
        "dirty": bool(_git(root, "status", "--porcelain", "--untracked-files=no").stdout.strip()),
        "history": _git(root, "rev-list", "HEAD").stdout.split(),
        "tags": {line.split()[0]: line.split()[-1] for line in listing.splitlines()},
    }


def dashboard_build(root: Path, dist: Path) -> list[Path]:
    """The built dashboard's files, refused when they are missing or older than their sources."""
    again = "Run `npm ci && npm run build` in dashboard/ and build the wheel again."
    missing = [name for name in DASHBOARD_FILES if not (dist / name).is_file()]
    if missing:
        raise ValueError(f"{dist} lacks {', '.join(missing)}. {again}")
    built = (dist / "index.html").stat().st_mtime
    sources = tracked(root, *(f"dashboard/{name}" for name in DASHBOARD_INPUTS))
    if dist == root / "dashboard" / "dist" and any(
        (root / name).stat().st_mtime > built for name in sources
    ):
        raise ValueError(f"{dist} is older than the dashboard's sources. {again}")
    return sorted(path for path in dist.rglob("*") if path.is_file())


def deploy_files(root: Path, dashboard: Path) -> dict[str, tuple[Path, str]]:
    """Each file of the deploy tree: where it is read from, and where the wheel holds it. The
    members' sources are the installed packages themselves."""
    found: dict[str, tuple[Path, str]] = {}
    for folder in INFRA:
        names = tracked(root, folder)
        if not names:
            raise ValueError(f"{folder} holds no tracked files, so the wheel could not deploy")
        found.update({name: (root / name, f"{TREE}/{name}") for name in names})
    for name in DEPLOY_FILES:
        if not (root / name).is_file():
            raise ValueError(f"{name} is missing, so the wheel could not deploy")
        found[name] = (root / name, f"{TREE}/{name}")
    for package, _ in members(root):
        member = package.relative_to(root).as_posix()
        project_file = f"{member}/pyproject.toml"
        found[project_file] = (root / project_file, f"{TREE}/{project_file}")
        for name in tracked(root, f"{member}/src"):
            inside = Path(name).relative_to(f"{member}/src").as_posix()
            found[name] = (root / name, inside)
    for built in dashboard_build(root, dashboard):
        served = f"dashboard/dist/{built.relative_to(dashboard).as_posix()}"
        found[served] = (built, f"{TREE}/{served}")
    return found


def stage_deploy(root: Path, into: Path, dashboard: Path) -> None:
    manifest: dict[str, dict[str, Any]] = {}
    for name, (source, at) in sorted(deploy_files(root, dashboard).items()):
        if at.startswith(f"{TREE}/"):
            _copy(source, into / at)
        manifest[name] = {
            "at": at,
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "mode": 0o755 if source.stat().st_mode & 0o100 else 0o644,
        }
    record = {**provenance(root), "files": manifest}
    (into / DEPLOY / "provenance.json").write_text(json.dumps(record, indent=1), encoding="utf-8")


def stage(root: Path, into: Path, dashboard: Path) -> None:
    """Lay the wheel's files out in INTO, with the pyproject.toml that builds them."""
    packages: set[str] = set()
    for folder, _ in members(root):
        source = f"{folder.relative_to(root).as_posix()}/src"
        for name in tracked(root, source):
            relative = Path(name).relative_to(source)
            packages.add(relative.parts[0])
            _copy(root / name, into / relative)
    for folder_name, inside in DATA.items():
        for name in tracked(root, folder_name):
            _copy(root / name, into / inside / Path(name).relative_to(folder_name))
    stage_deploy(root, into, dashboard)
    _copy(root / "LICENSE", into / "LICENSE")
    table = project(root)
    scripts = table.pop("scripts")
    lines = [
        "[build-system]",
        'requires = ["hatchling"]',
        'build-backend = "hatchling.build"',
        "[project]",
        *(f"{key} = {json.dumps(value)}" for key, value in table.items()),
        "[project.scripts]",
        *(f"{key} = {json.dumps(value)}" for key, value in scripts.items()),
        "[tool.hatch.build.targets.wheel]",
        f"packages = {json.dumps(sorted(packages))}",
    ]
    (into / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def build(root: Path, out: Path, dashboard: Path | None = None) -> Path:
    with tempfile.TemporaryDirectory() as scratch:
        staged = Path(scratch) / "staged"
        made = Path(scratch) / "made"
        stage(root, staged, dashboard or root / "dashboard" / "dist")
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(made), str(staged)],
            check=True,
            stdout=sys.stderr,
        )
        (wheel,) = made.glob("*.whl")
        out.mkdir(parents=True, exist_ok=True)
        return Path(shutil.copy2(wheel, out / wheel.name))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "dist", help="where to put the wheel")
    parser.add_argument("--dashboard", type=Path, help="the built dashboard (dashboard/dist)")
    args = parser.parse_args(argv)
    try:
        if _git(ROOT, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            raise ValueError(
                "This clone is shallow, so the wheel could not tell which commits it contains. "
                "Run `git fetch --unshallow` and build again."
            )
        print(build(ROOT, args.out, args.dashboard))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
