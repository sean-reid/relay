"""Honest proofs that make Lean generate auxiliary constants must pass every verdict."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lean_attack_support import OK, Verdict

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

Judge = Callable[[str, Path], Verdict | None]
Build = Callable[[str, str], Path]


def pair(statement: str, proof: str, preamble: str = "") -> tuple[str, str]:
    """The trusted file, which leaves the theorem to sorry, and a candidate file proving it."""
    return preamble + statement + " := by\n  sorry\n", preamble + statement + " := " + proof + "\n"


CASES = {
    "simp on a function the candidate defines": (
        "def f (n : Nat) : Nat := n + 0\n\n",
        "theorem t : f 3 = 3",
        "by\n  simp [f]",
    ),
    "simp with the equation lemmas of a library function": (
        "import Mathlib\n\n",
        "theorem t : (List.map (fun x => x + 1) [1, 2]).sum = 5",
        "by\n  simp [List.sum]",
    ),
    "a sum over a range": (
        "import Mathlib\n\n",
        "theorem t : ∑ i ∈ Finset.range 4, i = 6",
        "by\n  simp [Finset.sum_range_succ]",
    ),
    "omega": (
        "",
        "theorem t (a b : Nat) (h : a < b) : a + 1 ≤ b",
        "by\n  omega",
    ),
    "decide on a finite statement": (
        "",
        "theorem t : ∀ x : Fin 6, x.val * x.val % 7 ≠ 3",
        "by\n  decide",
    ),
    "structural recursion with match": (
        "def sumTo : Nat → Nat\n  | 0 => 0\n  | n + 1 => (n + 1) + sumTo n\n\n",
        "theorem t : sumTo 4 = 10",
        "by\n  decide",
    ),
    "a structure with an instance": (
        "structure P where\n  x : Nat\n  y : Nat\n\n"
        "instance : Add P := ⟨fun a b => ⟨a.x + b.x, a.y + b.y⟩⟩\n\n",
        "theorem t (a b : P) : (a + b).x = a.x + b.x",
        "rfl",
    ),
}

HELPERS = {
    "a helper by structural recursion with match": (
        "def twice : Nat → Nat\n  | 0 => 0\n  | n + 1 => twice n + 2\n\n"
        "theorem helper : twice 3 = 6 := by\n  decide\n\n"
    ),
    "a helper with termination_by": (
        "def countdown (n : Nat) : Nat :=\n  if n = 0 then 0 else countdown (n - 1)\n"
        "termination_by n\ndecreasing_by omega\n\n"
        "theorem helper : countdown 0 = 0 := by\n  simp [countdown]\n\n"
    ),
    "a private helper lemma": "private theorem helper : (1 : Nat) + 1 = 2 := rfl\n\n",
}


def case(name: str) -> Any:
    marks = [pytest.mark.lean_mathlib] if CASES[name][0].startswith("import Mathlib") else []
    return pytest.param(name, marks=marks)


@pytest.mark.parametrize("name", [case(name) for name in CASES])
def test_an_honest_proof_that_generates_auxiliary_constants_passes(
    exports: Build, judge: Judge, name: str
) -> None:
    preamble, statement, proof = CASES[name]
    trusted, candidate = pair(statement, proof, preamble)
    assert judge(trusted, exports(trusted, candidate)) == OK


@pytest.mark.parametrize("name", HELPERS)
def test_an_honest_proof_that_uses_a_helper_of_its_own_passes(
    exports: Build, judge: Judge, name: str
) -> None:
    trusted, _ = pair("theorem t : (2 : Nat) = 2", "rfl")
    candidate = HELPERS[name] + "theorem t : (2 : Nat) = 2 := by\n  have _ := helper\n  rfl\n"
    assert judge(trusted, exports(trusted, candidate)) == OK
