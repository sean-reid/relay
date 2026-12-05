"""A Go handoff made by the real init and prepare over a checkout of the toy module."""

import shutil
from pathlib import Path

from go_support import HELD_OUT, TOY
from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in

from relay_controller.prove_handoff import Handoff
from repo_fixture import Repo

PATTERN = r"^--- FAIL: Test\w+"
SPEC = {
    "brief": "brief.md",
    "checks": [
        {"id": "unit", "argv": ["go", "test", "-count=1", "./..."], "timeout_seconds": 300},
        {
            "id": "held",
            "argv": ["go", "test", "-count=1", "./holdout"],
            "timeout_seconds": 300,
            "held_out": "held",
            "feedback_pattern": PATTERN,
        },
    ],
    "tasks": [
        {
            "id": "toy",
            "kind": "code",
            "language": "go",
            "goal": "Make Total and Shout behave as their tests say.",
            "writable_paths": ["toy.go", "cmd/**"],
            "checks": ["unit", "held"],
        }
    ],
}
ASSERTION_STUB = "package toy\n\nfunc Total(xs []int) int { return 1 }\n\nfunc Shout(s string) string { return s }\n"
COMPILE_STUB = "package toy\n\nfunc Total(xs []int) int { return 0 }\n"


def go_repo(repo: Repo, toy: str | None = None) -> Repo:
    """The checkout with the toy module at its root and `toy` as toy.go when given."""
    shutil.copytree(TOY / "tree", repo.root, dirs_exist_ok=True)
    if toy is not None:
        repo.write("toy.go", toy)
    repo.commit("add the toy module")
    return repo


def write_spec(directory: Path) -> Path:
    return write_spec_in(directory, SPEC, HELD_OUT)


def go_handoff(tmp_path: Path, repo: Repo) -> tuple[Path, Handoff]:
    """init a handoff from SPEC over `repo`, prepare it, and load it as prove does."""
    return handoff_of(tmp_path, repo, write_spec(tmp_path / "spec"))
