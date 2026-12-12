"""A tofu handoff made by the real init and prepare over a checkout of the toy project."""

import copy
import shutil
from pathlib import Path
from typing import Any

import yaml
from tofu_support import TOY

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_controller.prove_handoff import Handoff, load_handoff
from repo_fixture import Repo

INIT = "tofu init -backend=false -input=false"
SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "checks": [
        {"id": "format", "argv": ["tofu", "fmt", "-check", "-recursive", "-diff"]},
        {"id": "validate", "argv": ["sh", "-c", f"{INIT} && tofu validate"]},
        {"id": "unit", "argv": ["sh", "-c", f"{INIT} && tofu test"], "timeout_seconds": 300},
        {"id": "lint", "argv": ["tflint"]},
        {"id": "policy", "argv": ["trivy", "config", "--quiet", "--exit-code", "1", "."]},
    ],
    "tasks": [
        {
            "id": "toy",
            "kind": "code",
            "language": "tofu",
            "goal": "Make the module pass its checks.",
            "writable_paths": ["*.tf"],
            "checks": ["format", "validate", "unit", "lint", "policy"],
        }
    ],
}
for item in SPEC["checks"]:
    item.setdefault("timeout_seconds", 120)


def tofu_repo(repo: Repo) -> Repo:
    """The checkout with the toy project at its root."""
    shutil.copytree(TOY / "tree", repo.root, dirs_exist_ok=True)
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


def tofu_handoff(tmp_path: Path, repo: Repo, change: Any = None) -> tuple[Path, Handoff]:
    """init a handoff from SPEC over `repo`, prepare it, and load it as prove does."""
    out = tmp_path / "handoff"
    made = initialize(write_spec(tmp_path / "spec", change), out, repo.root)
    assert made.problems == []
    ready = prepare(out, repo.root)
    assert ready.ready, ready.problems
    return out, load_handoff(out)
