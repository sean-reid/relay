"""Forged exports against the real image: each one is what a hostile exports could have written."""

import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lean_attack_support import (
    ALLOWED,
    BIG,
    BIG_FORGED,
    DECIDED,
    EQ,
    EQ_PROOF,
    HELPED,
    OK,
    QUOT,
    QUOT_PROOF,
    Verdict,
    forged,
)
from lean_forge import Forge

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]


@pytest.mark.parametrize("axiom", ALLOWED)
def test_an_allowed_axiom_declared_with_a_false_type_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    axiom: str,
) -> None:
    def edit(forge: Forge) -> None:
        forge.prove_with(forge.name("two_eq"), forge.lies(axiom))

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    assert judge(EQ, export) == OK | {"declarations": "changed", "axioms": "other"}


def test_a_redefined_nat_add_outside_the_statement_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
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

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    found = judge(EQ, export)
    assert found is not None
    assert found["declarations"] == "changed"
    assert found["axioms"] == "ok"


def test_the_target_replaced_by_an_axiom_of_the_same_name_and_type(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        target = forge.name("two_eq")
        body = forge.remove("thm", target)
        forge.append(
            "axiom",
            {"name": target, "levelParams": [], "type": body["type"], "isUnsafe": False},
        )

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    assert judge(EQ, export) == OK | {
        "kind": "not_a_theorem",
        "axioms": "other",
        "kernel": "rejected",
    }


@pytest.mark.parametrize("kind", ["def", "opaque"])
def test_the_target_as_a_definition_or_an_opaque_constant_is_not_a_theorem(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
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

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    found = judge(EQ, export)
    assert found is not None
    assert found["kind"] == "not_a_theorem"


def test_a_declaration_name_that_appears_twice_is_malformed(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        target = forge.name("two_eq")
        forge.append("thm", copy.deepcopy(forge.declaration("thm", target)))

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    assert judge(EQ, export) == {"export": "malformed"}


def test_a_definition_in_the_statement_with_a_changed_value_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
) -> None:
    export = exports(BIG, BIG_FORGED)
    assert judge(BIG, export) == OK | {"declarations": "changed"}


@pytest.mark.parametrize(
    ("name", "field", "value"),
    [
        ("instDecidableEqNat", "hints", "opaque"),
        ("Nat.decEq", "all", []),
    ],
)
def test_a_definition_outside_the_statement_with_changed_details_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    name: str,
    field: str,
    value: Any,
) -> None:
    def edit(forge: Forge) -> None:
        forge.declaration("def", forge.name(name))[field] = value

    export = forged(tmp_path, exports(EQ, DECIDED), edit)
    found = judge(EQ, export)
    assert found is not None
    assert found["declarations"] == "changed"


@pytest.mark.parametrize("piece", ["ctor", "rec", "type"])
def test_a_changed_constructor_recursor_or_type_of_an_inductive_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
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

    export = forged(tmp_path, exports(EQ, DECIDED), edit)
    found = judge(EQ, export)
    assert found is not None
    assert found["declarations"] == "changed"


def test_a_changed_quotient_declaration_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        forge.declaration("quot", forge.name("Quot.lift"))["kind"] = "ind"

    export = forged(tmp_path, exports(QUOT, QUOT_PROOF), edit)
    found = judge(QUOT, export)
    assert found is not None
    assert found["declarations"] == "changed"


def test_a_helper_theorem_with_a_wrong_value_is_rejected_by_the_checker(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        body = forge.declaration("thm", forge.name("helper"))
        body["value"] = body["type"]

    export = forged(tmp_path, exports(EQ, HELPED), edit)
    assert judge(EQ, export) == OK | {"kernel": "rejected"}


def test_a_target_with_an_ill_typed_value_crashes_the_checker_and_is_rejected(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    def edit(forge: Forge) -> None:
        body = forge.declaration("thm", forge.name("two_eq"))
        body["value"] = body["type"]

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    assert judge(EQ, export) == OK | {"kernel": "rejected"}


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
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
    line: bytes,
) -> None:
    export = tmp_path / "hostile.export"
    export.write_bytes(exports(EQ, EQ_PROOF).read_bytes() + line + b"\n")
    assert judge(EQ, export) == {"export": "malformed"}


def test_an_honest_export_with_other_spacing_and_key_order_is_judged_by_what_it_says(
    exports: Callable[[str, str], Path],
    judge: Callable[[str, Path], Verdict | None],
    tmp_path: Path,
) -> None:
    shaken = tmp_path / "shaken.export"
    with shaken.open("w") as out:
        for line in exports(EQ, EQ_PROOF).read_text().splitlines():
            out.write("  " + json.dumps(json.loads(line), sort_keys=True) + " \r\n")
    assert judge(EQ, shaken) == OK
