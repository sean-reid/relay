"""A Rust handoff made by the real init and prepare over a checkout of the toy crate."""

import shutil
from pathlib import Path

from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in
from rust_support import HELD_OUT, TOY

from relay_controller.prove_handoff import Handoff
from repo_fixture import Repo

PATTERN = r"^test \S+ \.\.\. FAILED$"
SPEC = {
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
RENDER = (
    "macro_rules! render {\n"
    "    ($($t:ty),*) => {\n"
    "        $(\n"
    "            paste::paste! {\n"
    "                pub fn [<render_ $t>](n: $t) -> String {\n"
    "                    itoa::Buffer::new().format(n).to_owned()\n"
    "                }\n"
    "            }\n"
    "        )*\n"
    "    };\n"
    "}\n\n"
    "render!(i64, u64);\n\n"
)
ASSERTION_STUB = (
    RENDER
    + "pub fn total(_: &[i64]) -> i64 {\n    1\n}\n\npub fn shout(s: &str) -> String {\n    s.to_owned()\n}\n"
)
COMPILE_STUB = RENDER + "pub fn total(xs: &[i64]) -> i64 {\n    xs.iter().sum()\n}\n"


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
