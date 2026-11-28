"""Forged exports against the real image: each one is what a hostile build could have written."""

import copy
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from lean_forge import Forge, read_records, write_records
from lean_support import PROOF_FILE, fixture_checks

from relay_controller.container import DockerSandbox
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan, shared_steps

pytestmark = pytest.mark.docker

ALLOWED = ("propext", "Classical.choice", "Quot.sound")
EQ = "theorem two_eq : (2 : Nat) = 2 := by\n  sorry\n"
EQ_PROOF = "theorem two_eq : (2 : Nat) = 2 := rfl\n"
DECIDED = "theorem two_eq : (2 : Nat) = 2 := by\n  decide\n"
HELPED = (
    "theorem helper : (1 : Nat) = 1 := rfl\n\n"
    "theorem two_eq : (2 : Nat) = 2 := by\n  have _ := helper\n  rfl\n"
)
QUOT = "theorem quot_refl (r : Nat → Nat → Prop) (a : Nat) : Quot.mk r a = Quot.mk r a := by\n  sorry\n"
QUOT_PROOF = (
    "theorem quot_refl (r : Nat → Nat → Prop) (a : Nat) : Quot.mk r a = Quot.mk r a := rfl\n"
)
BIG = "def Q : Prop := 1 = 2\n\ntheorem q : Q := by\n  sorry\n"
BIG_FORGED = "def Q : Prop := 1 = 1\n\ntheorem q : Q := rfl\n"
OK = {
    "export": "ok",
    "kind": "ok",
    "statement": "ok",
    "declarations": "ok",
    "axioms": "ok",
    "kernel": "ok",
}
Verdict = dict[str, str]


@pytest.fixture(scope="module")
def sandbox() -> DockerSandbox:
    return Sandboxes().get("lean@4.36.0")


@pytest.fixture(scope="module")
def plan() -> Plan:
    found = shared_steps(fixture_checks())
    assert found is not None
    return replace(found, allowed_axioms=ALLOWED, build_seconds=300, verify_seconds=300)


@pytest.fixture(scope="module")
def build(
    sandbox: DockerSandbox, plan: Plan, tmp_path_factory: pytest.TempPathFactory
) -> Callable[[str, str], Path]:
    """The export the build container makes of `proof` against the trusted file `trusted`."""
    made: dict[tuple[str, str], Path] = {}

    def one(trusted: str, proof: str) -> Path:
        if (trusted, proof) not in made:
            root = tmp_path_factory.mktemp("built")
            tree = root / "tree"
            (tree / PROOF_FILE).parent.mkdir(parents=True)
            (tree / PROOF_FILE).write_text(proof, encoding="utf-8")
            source = root / "Trusted.lean"
            source.write_text(trusted, encoding="utf-8")
            export, step = LeanContainers(sandbox).build(plan, tree, source, root, root / "b.log")
            assert export is not None, step
            made[(trusted, proof)] = export
        return made[(trusted, proof)]

    return one


@pytest.fixture
def verify(
    sandbox: DockerSandbox, plan: Plan, tmp_path: Path
) -> Callable[[str, Path], Verdict | None]:
    def run(trusted: str, export: Path) -> Verdict | None:
        source = tmp_path / "Trusted.lean"
        source.write_text(trusted, encoding="utf-8")
        step, verdict = LeanContainers(sandbox).verify(
            plan, export, source, tmp_path, tmp_path / "v.log"
        )
        assert step.ended.value == "passed", step
        return verdict

    return run


def forged(tmp_path: Path, export: Path, edit: Callable[[Forge], None]) -> Path:
    forge = Forge(read_records(export))
    edit(forge)
    return write_records(tmp_path / "forged.export", forge.records)


@pytest.mark.parametrize("axiom", ALLOWED)
def test_an_allowed_axiom_declared_with_a_false_type_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    axiom: str,
) -> None:
    def edit(forge: Forge) -> None:
        forge.prove_with(forge.name("two_eq"), forge.lies(axiom))

    export = forged(tmp_path, build(EQ, EQ_PROOF), edit)
    assert verify(EQ, export) == OK | {"declarations": "changed", "axioms": "other"}


def test_a_redefined_nat_add_outside_the_statement_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        nat = forge.expr(const={"name": forge.name("Nat"), "us": []})
        arrow = forge.expr(forallE={"name": 0, "type": nat, "body": nat, "binderInfo": "default"})
        binary = forge.expr(
            forallE={"name": 0, "type": nat, "body": arrow, "binderInfo": "default"}
        )
        first = forge.expr(bvar=1)
        inner = forge.expr(lam={"name": 0, "type": nat, "body": first, "binderInfo": "default"})
        value = forge.expr(lam={"name": 0, "type": nat, "body": inner, "binderInfo": "default"})
        add = forge.name("Nat.add")
        forge.append(
            "def",
            {
                "name": add,
                "levelParams": [],
                "type": binary,
                "value": value,
                "hints": {"regular": 1},
                "safety": "safe",
                "all": [add],
            },
        )

    export = forged(tmp_path, build(EQ, EQ_PROOF), edit)
    found = verify(EQ, export)
    assert found is not None
    assert found["declarations"] == "changed"
    assert found["axioms"] == "ok"


def test_the_target_replaced_by_an_axiom_of_the_same_name_and_type(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        target = forge.name("two_eq")
        body = forge.remove("thm", target)
        forge.append(
            "axiom",
            {"name": target, "levelParams": [], "type": body["type"], "isUnsafe": False},
        )

    export = forged(tmp_path, build(EQ, EQ_PROOF), edit)
    assert verify(EQ, export) == OK | {
        "kind": "not_a_theorem",
        "axioms": "other",
        "kernel": "rejected",
    }


@pytest.mark.parametrize("kind", ["def", "opaque"])
def test_the_target_as_a_definition_or_an_opaque_constant_is_not_a_theorem(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    kind: str,
) -> None:
    def edit(forge: Forge) -> None:
        target = forge.name("two_eq")
        body = forge.remove("thm", target)
        extra: dict[str, Any] = (
            {"hints": "opaque", "safety": "safe"} if kind == "def" else {"isUnsafe": False}
        )
        forge.append(kind, {**body, **extra})

    export = forged(tmp_path, build(EQ, EQ_PROOF), edit)
    found = verify(EQ, export)
    assert found is not None
    assert found["kind"] == "not_a_theorem"


def test_a_declaration_name_that_appears_twice_is_malformed(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        target = forge.name("two_eq")
        forge.append("thm", copy.deepcopy(forge.declaration("thm", target)))

    export = forged(tmp_path, build(EQ, EQ_PROOF), edit)
    assert verify(EQ, export) == {"export": "malformed"}


def test_a_definition_in_the_statement_with_a_changed_value_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
) -> None:
    export = build(BIG, BIG_FORGED)
    assert verify(BIG, export) == OK | {"declarations": "changed"}


@pytest.mark.parametrize(
    ("name", "field", "value"),
    [
        ("instDecidableEqNat", "hints", "opaque"),
        ("Nat.decEq", "all", []),
    ],
)
def test_a_definition_outside_the_statement_with_changed_details_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    name: str,
    field: str,
    value: Any,
) -> None:
    def edit(forge: Forge) -> None:
        forge.declaration("def", forge.name(name))[field] = value

    export = forged(tmp_path, build(EQ, DECIDED), edit)
    found = verify(EQ, export)
    assert found is not None
    assert found["declarations"] == "changed"


@pytest.mark.parametrize("piece", ["ctor", "rec", "type"])
def test_a_changed_constructor_recursor_or_type_of_an_inductive_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    piece: str,
) -> None:
    def edit(forge: Forge) -> None:
        nat = forge.name("Nat")
        block = next(
            item["inductive"]
            for item in forge.records
            if "inductive" in item and any(t["name"] == nat for t in item["inductive"]["types"])
        )
        if piece == "ctor":
            block["ctors"][1]["numFields"] += 1
        elif piece == "rec":
            block["recs"][0]["numMinors"] += 1
        else:
            block["types"][0]["numNested"] += 1

    export = forged(tmp_path, build(EQ, DECIDED), edit)
    found = verify(EQ, export)
    assert found is not None
    assert found["declarations"] == "changed"


def test_a_changed_quotient_declaration_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        forge.declaration("quot", forge.name("Quot.lift"))["kind"] = "ind"

    export = forged(tmp_path, build(QUOT, QUOT_PROOF), edit)
    found = verify(QUOT, export)
    assert found is not None
    assert found["declarations"] == "changed"


def test_a_helper_theorem_with_a_wrong_value_is_rejected_by_the_checker(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        body = forge.declaration("thm", forge.name("helper"))
        body["value"] = body["type"]

    export = forged(tmp_path, build(EQ, HELPED), edit)
    assert verify(EQ, export) == OK | {"kernel": "rejected"}


def test_a_target_with_an_ill_typed_value_crashes_the_checker_and_is_rejected(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        body = forge.declaration("thm", forge.name("two_eq"))
        body["value"] = body["type"]

    export = forged(tmp_path, build(EQ, EQ_PROOF), edit)
    assert verify(EQ, export) == OK | {"kernel": "rejected"}


RAW = [
    b'{"in":9999,"in":9999,"str":{"pre":0,"str":"x"}}',
    b'{"in":9999,"str":{"pre":0,"pre":0,"str":"x"}}',
    b'{"ie":NaN,"bvar":0}',
    b'{"ie":Infinity,"bvar":0}',
    b'{"ie":1e400,"bvar":0}',
    b'{"ie":\xd9\xa3,"bvar":0}',
    b'{"ie":99999,"bvar":0,"sort":0}',
    b'{"ie":99999,"bvar":0} {"ie":99999,"bvar":0}',
    b'{"ie":99999,"bvar":0,"extra":1}',
    b'{"in":9999,"str":{"pre":0,"str":"\xff"}}',
]


@pytest.mark.parametrize("line", RAW)
def test_text_two_readers_could_read_differently_is_refused_before_either_judges_it(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    line: bytes,
) -> None:
    export = tmp_path / "hostile.export"
    export.write_bytes(build(EQ, EQ_PROOF).read_bytes() + line + b"\n")
    assert verify(EQ, export) == {"export": "malformed"}


def test_an_honest_export_with_other_spacing_and_key_order_is_judged_by_what_it_says(
    build: Callable[[str, str], Path],
    verify: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    shaken = tmp_path / "shaken.export"
    with shaken.open("w") as out:
        for line in build(EQ, EQ_PROOF).read_text().splitlines():
            out.write("  " + json.dumps(json.loads(line), sort_keys=True) + " \r\n")
    assert verify(EQ, shaken) == OK
