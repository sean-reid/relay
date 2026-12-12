"""A TypeScript handoff made by the real init and prepare over a checkout of the toy project."""

import shutil
from pathlib import Path
from typing import Any

from handoff_support import handoff_of
from handoff_support import write_spec as write_spec_in
from node_support import HELD_OUT, TOY, toy_source

from relay_controller.prove_handoff import Handoff
from repo_fixture import Repo

PATTERN = r"FAIL  \S+ > .+"
SPEC: dict[str, Any] = {
    "brief": "brief.md",
    "checks": [
        {"id": "unit", "argv": ["npx", "vitest", "run"], "timeout_seconds": 600},
        {
            "id": "held",
            "argv": ["npx", "vitest", "run", "test/held/holdout.test.ts"],
            "timeout_seconds": 600,
            "held_out": "held",
            "feedback_pattern": PATTERN,
        },
    ],
    "tasks": [
        {
            "id": "toy",
            "kind": "code",
            "language": "typescript",
            "goal": "Make total and shout behave as their tests say.",
            "writable_paths": ["src/**"],
            "checks": ["unit", "held"],
        }
    ],
}
CACHED = Path(__file__).parent / "node_cached"
LIB = (TOY / "tree" / "src" / "lib.ts").read_text()
ASSERTION_STUB = LIB.replace("xs.reduce((sum, x) => sum + x, 0)", "xs.length + 1").replace(
    "`${s.toUpperCase()}!`", "s"
)
SHOUT = "export function shout(s: string): string {\n  return `${s.toUpperCase()}!`;\n}\n"
SYNTAX_STUB = LIB.replace(SHOUT, "export function (")


def node_repo(repo: Repo, lib: str | None = None, fetched: bool = False) -> Repo:
    """The checkout with the toy project at its root and `lib` as src/lib.ts when given. The
    cache is the fetched one for sandbox runs and the small committed one otherwise."""
    if fetched:
        shutil.copytree(toy_source(), repo.root, dirs_exist_ok=True)
    else:
        shutil.copytree(
            TOY / "tree", repo.root, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".npm-cache")
        )
        shutil.copytree(CACHED / ".npm-cache", repo.root / ".npm-cache", dirs_exist_ok=True)
    if lib is not None:
        repo.write("src/lib.ts", lib)
    repo.commit("add the toy project")
    return repo


def write_spec(directory: Path) -> Path:
    return write_spec_in(directory, SPEC, HELD_OUT)


def node_handoff(tmp_path: Path, repo: Repo) -> tuple[Path, Handoff]:
    """init a handoff from SPEC over `repo`, prepare it, and load it as prove does."""
    return handoff_of(tmp_path, repo, write_spec(tmp_path / "spec"))
