"""A prepared handoff of plain-Lean proof tasks, and a stand-in for the model that writes the
proof file each attempt is scripted to write."""

from collections.abc import Callable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from relay_controller.vet_attack import Tried
from relay_controller.worker import Assignment
from repo_fixture import Repo

OFF_BY_ONE = (
    "theorem odd_sum_late (n : Nat) :\n"
    "    (List.range (n + 1)).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n := by\n"
    "  sorry\n"
)
NEGATED_OFF_BY_ONE = (
    "theorem odd_sum_late_negation : ¬ ∀ (n : Nat),\n"
    "    (List.range (n + 1)).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n := by\n"
    "  intro h\n  have h0 := h 0\n  simp at h0\n"
)
NEVER = "theorem never (n : Nat) (h : n < 0) : n = 5 := by\n  sorry\n"
POWER = "theorem power : 2 ^ 20 % 7 = 4 := by\n  sorry\n"
SQUARE = "theorem square (n : Nat) : n * n = n ^ 2 := by\n  sorry\n"
SHARED = "variable (n : Nat)\n\ntheorem shared : n + 0 = n := by\n  sorry\n"

KEEP = "theorem keep (n : Nat) : n + 0 = n := by\n  sorry\n"

STATEMENTS = {
    "off-by-one": (OFF_BY_ONE, "odd_sum_late"),
    "vacuous": (NEVER, "never"),
    "unfinished": (SQUARE.replace("square", "unfinished"), "unfinished"),
    "native": (POWER, "power"),
    "different": (SQUARE, "square"),
    "unstated": (SHARED, "shared"),
    "original": (KEEP, "keep"),
    "renamed": (KEEP.replace("keep", "renamed"), "renamed"),
}

Written = Mapping[tuple[str, str], str | None]


def build(repo: Repo, tmp_path: Path, only: tuple[str, ...] | None = None) -> Path:
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    tasks: list[dict[str, Any]] = []
    for name, (text, theorem) in STATEMENTS.items():
        if only is not None and name not in only:
            continue
        repo.write(f"Proofs/{name}.lean", text)
        tasks.append(
            {
                "id": name,
                "kind": "lean_proof",
                "proof_file": f"Proofs/{name}.lean",
                "theorem": theorem,
            }
        )
    repo.commit("add the statements")
    spec = tmp_path / "spec" / "spec.yaml"
    spec.parent.mkdir()
    (spec.parent / "brief.md").write_text("# Goal\n\nProve the statements.\n")
    spec.write_text(yaml.safe_dump({"brief": "brief.md", "tasks": tasks}, sort_keys=False))
    out = tmp_path / "handoff"
    assert initialize(spec, out, repo.root).problems == []
    assert prepare(out, repo.root).ready
    return out


class Scripted:
    """Writes the proof file each (task, kind) is scripted to write, commits it as a worker's
    attempt is committed, and reports four turns and two cents; an attempt with no script ends
    without a candidate."""

    def __init__(self, commit: Callable[[Path, str], str], written: Written) -> None:
        self._commit = commit
        self._written = written
        self.assignments: list[Assignment] = []

    def __call__(self, assignment: Assignment) -> Tried:
        self.assignments.append(assignment)
        task, _, kind = assignment.task.id.rpartition("-")
        text = self._written.get((task, kind))
        if text is None:
            return Tried(None, 3, Decimal("0.01"), "the model found no proof")
        (assignment.tree / assignment.task.writable_paths[0]).write_text(text, encoding="utf-8")
        return Tried(self._commit(assignment.tree, "write a proof"), 4, Decimal("0.02"))
