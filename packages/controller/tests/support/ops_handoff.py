"""An ops handoff made by the real init and prepare over a checkout of the toy project."""

import copy
import shutil
from pathlib import Path
from typing import Any

import yaml
from ops_support import TOY

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_controller.prove_handoff import Handoff, load_handoff
from repo_fixture import Repo

SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "checks": [
        {"id": "lint", "argv": ["shellcheck", "bin/greet.sh"], "timeout_seconds": 120},
        {"id": "format", "argv": ["shfmt", "-d", "bin"], "timeout_seconds": 120},
        {"id": "unit", "argv": ["bats", "test"], "timeout_seconds": 300},
        {
            "id": "workflows",
            "argv": ["sh", "-c", "actionlint .github/workflows/*.y*ml"],
            "timeout_seconds": 120,
        },
        {
            "id": "audit",
            "argv": ["zizmor", "--offline", ".github/workflows"],
            "timeout_seconds": 120,
        },
    ],
    "tasks": [
        {
            "id": "toy",
            "kind": "code",
            "language": "shell",
            "goal": "Make greet.sh pass its checks.",
            "writable_paths": ["bin/**"],
            "checks": ["lint", "format", "unit", "workflows", "audit"],
        }
    ],
}


def ops_repo(repo: Repo, script: str | None = None) -> Repo:
    """The checkout with the toy project at its root and `script` as bin/greet.sh when given."""
    shutil.copytree(TOY / "tree", repo.root, dirs_exist_ok=True)
    if script is not None:
        repo.write("bin/greet.sh", script)
    repo.commit("add the toy project")
    return repo


def write_spec(directory: Path, change: Any = None) -> Path:
    """A spec directory: the brief and spec.yaml, SPEC changed in place by `change` when given."""
    directory.mkdir(parents=True)
    (directory / "brief.md").write_text("# Goal\n\nMake the checks pass.\n")
    spec = copy.deepcopy(SPEC)
    if change is not None:
        change(spec)
    path = directory / "spec.yaml"
    path.write_text(yaml.safe_dump(spec, sort_keys=False))
    return path


def ops_handoff(tmp_path: Path, repo: Repo, change: Any = None) -> tuple[Path, Handoff]:
    """init a handoff from SPEC over `repo`, prepare it, and load it as prove does."""
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec", change), out, repo.root)
    assert made.problems == []
    ready = prepare(out, repo.root)
    assert ready.ready, ready.problems
    return out, load_handoff(out)
