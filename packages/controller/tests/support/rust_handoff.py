"""A Rust handoff made by the real init and prepare over a checkout of the toy crate."""

import shutil
from pathlib import Path
from typing import Any

from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in
from rust_support import HELD_OUT, TOY

from relay_controller.prove_handoff import Handoff
from repo_fixture import Repo

PATTERN = r"^test \S+ \.\.\. FAILED$"
SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "checks": [
        {"id": "unit", "argv": ["cargo", "test"], "timeout_seconds": 600},
        {
            "id": "held",
            "argv": ["cargo", "test", "--test", "holdout"],
            "timeout_seconds": 600,
            "held_out": "held",
            "feedback_pattern": PATTERN,
        },
    ],
    "tasks": [
        {
            "id": "toy",
            "kind": "code",
            "language": "rust",
            "goal": "Make total and shout behave as their tests say.",
            "writable_paths": ["src/**"],
            "checks": ["unit", "held"],
        }
    ],
}
LIB = (TOY / "tree" / "src" / "lib.rs").read_text()
SHOUT = 'pub fn shout(s: &str) -> String {\n    format!("{}!", s.to_uppercase())\n}\n\n'
ASSERTION_STUB = LIB.replace("xs.iter().sum()", "xs.len() as i64 + 1").replace(
    'format!("{}!", s.to_uppercase())', "s.to_owned()"
)
COMPILE_STUB = LIB.replace(SHOUT, "")


def rust_repo(repo: Repo, lib: str | None = None) -> Repo:
    """The checkout with the toy crate at its root and `lib` as src/lib.rs when given."""
    shutil.copytree(TOY / "tree", repo.root, dirs_exist_ok=True)
    if lib is not None:
        repo.write("src/lib.rs", lib)
    repo.commit("add the toy crate")
    return repo


def write_spec(directory: Path) -> Path:
    return write_spec_in(directory, SPEC, HELD_OUT)


def rust_handoff(tmp_path: Path, repo: Repo) -> tuple[Path, Handoff]:
    """init a handoff from SPEC over `repo`, prepare it, and load it as prove does."""
    return handoff_of(tmp_path, repo, write_spec(tmp_path / "spec"))
