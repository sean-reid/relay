"""A prepared handoff with three plain-Lean proof tasks that list instances."""

from pathlib import Path
from typing import Any

import yaml

from relay_cli.init import initialize
from relay_cli.prepare import prepare
from repo_fixture import Repo

STATEMENTS = {
    "odd-sum": (
        "/-- The sum of the first n odd numbers is n squared. -/\n"
        "theorem odd_sum (n : Nat) :\n"
        "    (List.range n).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n := by\n"
        "  sorry\n"
    ),
    "off-by-one": (
        "theorem odd_sum_late (n : Nat) :\n"
        "    (List.range (n + 1)).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n := by\n"
        "  sorry\n"
    ),
    "namespaced": (
        "namespace Shapes\n\n"
        "theorem succ_pos' (n : Nat) (h : 0 < n) : 0 < n + 1 := by\n  sorry\n\n"
        "end Shapes\n"
    ),
    "any-function": (
        "theorem same_everywhere (n : Nat) (f : Nat → Nat) : f n = f n := by\n  sorry\n"
    ),
}
THEOREMS = {
    "odd-sum": "odd_sum",
    "off-by-one": "odd_sum_late",
    "namespaced": "succ_pos'",
    "any-function": "same_everywhere",
}
INSTANCES = {
    "odd-sum": [{"args": "0"}, {"args": "5"}, {"args": "12"}],
    "off-by-one": [{"args": "0"}, {"args": "4"}],
    "namespaced": [{"args": "0"}, {"args": "3"}],
    "any-function": [{"args": "3"}],
}


def build(repo: Repo, tmp_path: Path, listed: bool = True) -> Path:
    repo.git("remote", "set-url", "origin", "git@github.com:example-org/example.git")
    tasks: list[dict[str, Any]] = []
    for name, text in STATEMENTS.items():
        repo.write(f"Proofs/{name}.lean", text)
        tasks.append(
            {
                "id": name,
                "kind": "lean_proof",
                "proof_file": f"Proofs/{name}.lean",
                "theorem": THEOREMS[name],
                **({"instances": INSTANCES[name]} if listed else {}),
                **(
                    {"source": "Adding the first n odd numbers gives n times n."}
                    if name == "off-by-one"
                    else {}
                ),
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
