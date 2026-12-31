"""Build the one wheel a release carries: every workspace member, the images and the skill.

    python3 scripts/build_dist.py [--out DIR]

The dependencies and commands are the union of the members'. Only files git tracks are packed.
"""

import argparse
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


def stage(root: Path, into: Path) -> None:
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


def build(root: Path, out: Path) -> Path:
    with tempfile.TemporaryDirectory() as scratch:
        staged = Path(scratch) / "staged"
        made = Path(scratch) / "made"
        stage(root, staged)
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
    print(build(ROOT, parser.parse_args(argv).out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
