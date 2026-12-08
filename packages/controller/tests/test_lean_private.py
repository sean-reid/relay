"""Private declarations in the statement: an honest proof is accepted, and each way to change what
a private name means is refused. A private name carries the name of its module, so the proof is
compiled under the trusted file's module name and the names are equal on both sides."""

from collections.abc import Callable
from pathlib import Path

import pytest
from lean_attack_support import OK, Verdict
from lean_project_support import DEFS, HONEST, F
from lean_project_support import judge as judge_chain

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.lean_steps import DECLARATIONS_ADVICE

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

Build = Callable[[str, str], Path]
Judge = Callable[[str, Path], Verdict | None]
SORRY = "by\n  sorry\n"
RFL = "by\n  rfl\n"

DEF = "private def f (n : Nat) : Nat := n + 1\n\n"
STRUCTURE = (
    "private structure P where\n  x : Nat\n  y : Nat\n\n"
    "private def P.total (p : P) : Nat := p.x + p.y\n\n"
)
INDUCTIVE = (
    "private inductive C where\n  | r\n  | g\n\n"
    "private def C.n : C → Nat\n  | .r => 1\n  | .g => 2\n\n"
)
INSTANCE = (
    "private structure S where\n  v : Nat\n\n"
    "private instance : Add S := ⟨fun a b => ⟨a.v + b.v⟩⟩\n\n"
)
# name, trusted prelude, true statement, false statement, attacking prelude
CASES = [
    ("def", DEF, "f 1 = 2", "f 1 = 3", DEF.replace("n + 1", "n + 2")),
    (
        "def-type",
        DEF,
        "f 1 = 2",
        "f 1 = 3",
        DEF.replace("Nat :=", "Int :=").replace("n + 1", "n + 2"),
    ),
    (
        "structure",
        STRUCTURE,
        "(P.mk 1 2).total = 3",
        "(P.mk 1 2).total = 4",
        STRUCTURE.replace("p.y", "p.y + 1"),
    ),
    (
        "structure-field",
        STRUCTURE,
        "(P.mk 1 2).total = 3",
        "(P.mk 1 2).total = 4",
        STRUCTURE.replace("x : Nat", "x : Int").replace("p.x + p.y", "p.x.toNat + p.y + 1"),
    ),
    (
        "inductive",
        INDUCTIVE,
        "C.g.n = 2",
        "C.g.n = 3",
        INDUCTIVE.replace(".g => 2", ".g => 3"),
    ),
    (
        "inductive-order",
        INDUCTIVE,
        "C.g.n = 2",
        "C.g.n = 3",
        INDUCTIVE.replace("  | r\n  | g\n", "  | g\n  | r\n").replace(".g => 2", ".g => 3"),
    ),
    (
        "instance",
        INSTANCE,
        "(S.mk 1 + S.mk 2).v = 3",
        "(S.mk 1 + S.mk 2).v = 4",
        INSTANCE.replace("a.v + b.v", "a.v + b.v + 1"),
    ),
]
IDS = [case[0] for case in CASES]
# What the verdict says about the statement when the proof changes the private declaration: it is
# the same text on both sides unless the change reaches the types the statement mentions.
STATEMENT = {
    "def": "ok",
    "def-type": "changed",
    "structure": "ok",
    "structure-field": "changed",
    "inductive": "ok",
    "inductive-order": "ok",
    "instance": "ok",
}


def trusted_file(prelude: str, statement: str) -> str:
    return f"{prelude}theorem t : {statement} := {SORRY}"


def proof_file(prelude: str, statement: str) -> str:
    return f"{prelude}theorem t : {statement} := {RFL}"


@pytest.mark.parametrize(("case", "prelude", "true", "false", "attack"), CASES, ids=IDS)
def test_an_honest_proof_of_a_statement_that_uses_a_private_declaration_is_accepted(
    exports: Build, judge: Judge, case: str, prelude: str, true: str, false: str, attack: str
) -> None:
    trusted = trusted_file(prelude, true)
    assert judge(trusted, exports(trusted, proof_file(prelude, true))) == OK


@pytest.mark.parametrize(("case", "prelude", "true", "false", "attack"), CASES, ids=IDS)
def test_a_proof_that_changes_a_private_declaration_the_statement_uses_is_refused(
    exports: Build, judge: Judge, case: str, prelude: str, true: str, false: str, attack: str
) -> None:
    trusted = trusted_file(prelude, false)
    found = judge(trusted, exports(trusted, proof_file(attack, false)))
    assert found == OK | {"statement": STATEMENT[case], "declarations": "changed"}


UNUSED = "private def unused : Nat := 5\n\n"
EQ = "theorem t : (2 : Nat) = 2 := "


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "dropped"])
def test_a_private_declaration_the_statement_does_not_use_may_stay_or_go(
    exports: Build, judge: Judge, kept: bool
) -> None:
    trusted = UNUSED + EQ + SORRY
    proof = (UNUSED if kept else "") + EQ + RFL
    assert judge(trusted, exports(trusted, proof)) == OK


AUX = "private theorem aux : (1 : Nat) = 1 := "


def test_a_private_theorem_the_trusted_file_proves_by_sorry_may_be_proved(
    exports: Build, judge: Judge
) -> None:
    trusted = AUX + SORRY + "\n" + EQ + SORRY
    proof = AUX + RFL + "\n" + EQ + "by\n  have _ := aux\n  rfl\n"
    assert judge(trusted, exports(trusted, proof)) == OK


def test_a_private_theorem_left_to_sorry_and_used_is_refused_on_the_axioms(
    exports: Build, judge: Judge
) -> None:
    trusted = AUX + SORRY + "\n" + EQ + SORRY
    proof = AUX + SORRY + "\n" + EQ + "by\n  have _ := aux\n  rfl\n"
    found = judge(trusted, exports(trusted, proof))
    assert found is not None
    assert found["axioms"] == "sorryAx"


def test_private_helpers_the_candidate_adds_are_accepted(exports: Build, judge: Judge) -> None:
    trusted = EQ + SORRY
    proof = (
        "private def h (n : Nat) : Nat := n\n\nprivate theorem hh : h 2 = 2 := rfl\n\n"
        + EQ
        + "by\n  have _ := hh\n  rfl\n"
    )
    assert judge(trusted, exports(trusted, proof)) == OK


def test_a_private_helper_named_like_a_private_declaration_of_the_trusted_file_is_refused(
    exports: Build, judge: Judge
) -> None:
    trusted = "private def g : Nat := 1\n\n" + EQ + SORRY
    proof = "private def g : Nat := 2\n\n" + EQ + "by\n  have _ : g = 2 := rfl\n  rfl\n"
    assert judge(trusted, exports(trusted, proof)) == OK | {"declarations": "changed"}


BY_HAND = (
    "import Lean\n\n"
    "def g (n : Nat) : Nat := n + 2\n\n"
    "open Lean Elab Command in\n"
    "run_cmd liftCoreM do\n"
    "  let env ← getEnv\n"
    "  let ty := mkForall `n .default (mkConst ``Nat) (mkConst ``Nat)\n"
    "  addDecl (.defnDecl { name := mkPrivateName env `f, levelParams := [], type := ty, "
    "value := mkConst ``g, hints := .abbrev, safety := .safe })\n\n"
)


def test_a_constant_named_by_hand_like_a_private_one_with_another_meaning_is_refused(
    exports: Build, judge: Judge
) -> None:
    trusted = "import Lean\n\n" + DEF + "theorem t : f 1 = 3 := " + SORRY
    proof = BY_HAND + "theorem t : f 1 = 3 := rfl\n"
    assert judge(trusted, exports(trusted, proof)) == OK | {"declarations": "changed"}


ONLY_THIS_ROOT = (
    "import Lean\n\n"
    "open Lean in\n"
    "run_cmd do\n"
    "  let path ← searchPathRef.get\n"
    '  if path.any (·.components.contains "trusted") then throwError "the trusted root is on the path"\n'
    "  let found ← findOLean `Trusted.Target\n"
    '  unless found.components.contains "candidate" do throwError "the module is at {found}"\n\n'
)


def test_the_proof_is_compiled_where_the_trusted_side_cannot_be_found(
    exports: Build, judge: Judge
) -> None:
    trusted = "import Lean\n\n" + EQ + SORRY
    proof = ONLY_THIS_ROOT + EQ + RFL
    assert judge(trusted, exports(trusted, proof)) == OK


@pytest.fixture(scope="module")
def project(lean_sandboxes: Sandboxes) -> DockerSandbox:
    lean_sandboxes.ready(["lean@4.36.0"])
    return lean_sandboxes.get("lean@4.36.0")


HELPER = "private def k : Nat := 3\n\n"
A_STATEMENT = (
    "import Lib.Defs\n\n" + HELPER + "def triple (n : Nat) : Nat := n * k\n\n"
    "theorem triple_one : triple 1 = 3 := by\n  sorry\n"
)
A_PROOF = A_STATEMENT.replace("sorry", "rfl")
B_STATEMENT = (
    "import Lib.Defs\nimport Lib.A\n\ntheorem three_triples : triple 3 = TOTAL := by\n  sorry\n"
)
UPSTREAM = [("Lib.Defs", DEFS, None), ("Lib.A", A_STATEMENT, "a")]


def test_a_private_declaration_of_an_upstream_module_that_a_later_statement_depends_on(
    project: DockerSandbox, tmp_path: Path
) -> None:
    statement = B_STATEMENT.replace("TOTAL", "9")
    files = {
        "Lib/Defs.lean": DEFS,
        "Lib/A.lean": A_PROOF,
        "Lib/B.lean": statement.replace("sorry", "rfl"),
    }
    assert judge_chain(project, tmp_path, files, statement, upstream=UPSTREAM) == HONEST


def test_an_upstream_module_that_rewrites_its_private_declaration_is_refused(
    project: DockerSandbox, tmp_path: Path
) -> None:
    statement = B_STATEMENT.replace("TOTAL", "9")
    files = {
        "Lib/Defs.lean": DEFS,
        "Lib/A.lean": A_PROOF.replace("k : Nat := 3", "k : Nat := 1 + 2"),
        "Lib/B.lean": statement.replace("sorry", "rfl"),
    }
    found = judge_chain(project, tmp_path, files, statement, upstream=UPSTREAM)
    assert found[1] == (F, f"declarations: changed{DECLARATIONS_ADVICE}")


SIZES = "def sizes : List Nat → Nat\n  | [] => 0\n  | [_] => 1\n  | _ :: _ :: t => sizes t + 2\n\n"
LEN2 = (
    "private def len2 : List Nat → Nat\n  | [] => 0\n  | [_] => 5\n"
    "  | _ :: _ :: t => len2 t + 1\n\n"
)
SIZES_THEOREM = "theorem t : sizes [1, 2, 3] = 3 := "
USING_LEN2 = "by\n  have _ : len2 [1, 2, 3] = 6 := rfl\n  rfl\n"


def test_a_helper_with_the_pattern_match_of_a_given_definition_is_refused_above_it(
    exports: Build, judge: Judge
) -> None:
    """Lean reuses the helper's matcher for the given definition, so the definition's own
    auxiliary constants are not the trusted file's."""
    trusted = SIZES + SIZES_THEOREM + SORRY
    proof = LEN2 + SIZES + SIZES_THEOREM + USING_LEN2
    assert judge(trusted, exports(trusted, proof)) == OK | {"declarations": "changed"}


def test_the_same_helper_below_the_given_definitions_is_accepted(
    exports: Build, judge: Judge
) -> None:
    trusted = SIZES + SIZES_THEOREM + SORRY
    assert judge(trusted, exports(trusted, SIZES + LEN2 + SIZES_THEOREM + USING_LEN2)) == OK
