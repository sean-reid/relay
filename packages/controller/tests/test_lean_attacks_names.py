"""Forged exports that lean on how new names, kinds and the reader's edges are treated."""

import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from lean_attack_support import EQ, EQ_PROOF, OK, Verdict, forged
from lean_forge import Forge

from relay_controller.container import DockerSandbox
from relay_controller.lean_steps import Step

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

FALSE = "theorem bad_eq : (2 : Nat) = 3 := by\n  sorry\n"
Judge = Callable[[str, Path], Verdict | None]
Build = Callable[[str, str], Path]
Judged = Callable[[str, Path], tuple[Step, Verdict | None]]


def target(forge: Forge) -> int:
    return forge.name("bad_eq")


def false_type(forge: Forge) -> int:
    return int(forge.declaration("thm", target(forge))["type"])


def give(forge: Forge, value: int) -> None:
    """Drop the sorry, and make `value` the proof of the false target."""
    forge.remove("axiom", forge.name("sorryAx"))
    body = forge.remove("thm", target(forge))
    body["value"] = value
    forge.append("thm", body)


def constant(forge: Forge, text: str) -> int:
    return forge.expr(const={"name": forge.name(text), "us": []})


def add_def(forge: Forge, name: str, value: int, safety: str = "safe") -> None:
    ident = forge.name(name)
    forge.append(
        "def",
        {
            "name": ident,
            "levelParams": [],
            "type": false_type(forge),
            "value": value,
            "hints": "opaque",
            "safety": safety,
            "all": [ident],
        },
    )


def show(found: Verdict | None) -> Verdict | None:
    print("VERDICT", found)
    return found


@pytest.mark.parametrize("safety", ["unsafe", "partial"])
def test_a_new_unsafe_or_partial_definition_that_uses_itself_is_refused(
    exports: Build, judge: Judge, tmp_path: Path, safety: str
) -> None:
    def edit(forge: Forge) -> None:
        value = constant(forge, "bad")
        add_def(forge, "bad", value, safety)
        give(forge, value)

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    assert show(judge(FALSE, export)) == {"export": "malformed"}


@pytest.mark.parametrize("safety", ["unsafe", "partial"])
def test_a_new_unsafe_or_partial_definition_is_a_changed_declaration(
    exports: Build, judge: Judge, tmp_path: Path, safety: str
) -> None:
    def edit(forge: Forge) -> None:
        add_def(forge, "bad", forge.expr(sort=0), safety)
        give(forge, constant(forge, "bad"))

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    found = show(judge(FALSE, export))
    assert found is not None
    assert found["declarations"] == "changed"


def test_a_new_unsafe_inductive_beside_an_unsafe_proof_is_refused(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    def edit(forge: Forge) -> None:
        forge.inductive(
            ["Bad"], [("Bad.mk", "Bad")], [("Bad.rec", ["Bad"])], false_type(forge), unsafe=True
        )
        value = constant(forge, "bad")
        add_def(forge, "bad", value, "unsafe")
        give(forge, value)

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    assert show(judge(FALSE, export)) == {"export": "malformed"}


def test_a_target_proved_by_itself_is_refused(exports: Build, judge: Judge, tmp_path: Path) -> None:
    def edit(forge: Forge) -> None:
        give(forge, constant(forge, "bad_eq"))

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    assert show(judge(FALSE, export)) == {"export": "malformed"}


def test_a_target_proved_by_a_constant_declared_after_it_is_refused(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    def edit(forge: Forge) -> None:
        give(forge, constant(forge, "later"))
        add_def(forge, "later", constant(forge, "bad_eq"))

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    assert show(judge(FALSE, export)) == {"export": "malformed"}


@pytest.mark.parametrize("kind", ["opaque", "def"])
def test_a_new_constant_with_an_ill_typed_value_cannot_prove_the_target(
    exports: Build, judge: Judge, tmp_path: Path, kind: str
) -> None:
    def edit(forge: Forge) -> None:
        ident = forge.name("liar")
        wrong = forge.expr(sort=0)
        body: dict[str, Any] = {
            "name": ident,
            "levelParams": [],
            "type": false_type(forge),
            "value": wrong,
            "all": [ident],
        }
        body |= {"isUnsafe": False} if kind == "opaque" else {"hints": "opaque", "safety": "safe"}
        forge.append(kind, body)
        give(forge, constant(forge, "liar"))

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    found = show(judge(FALSE, export))
    assert found is not None
    assert found["kernel"] == "rejected"


def test_a_new_inductive_with_a_made_up_recursor_cannot_prove_the_target(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    def edit(forge: Forge) -> None:
        forge.inductive(
            ["Fake"], [("Fake.mk", "Fake")], [("Fake.rec", ["Fake"])], false_type(forge)
        )
        mk = constant(forge, "Fake.mk")
        give(forge, forge.expr(app={"fn": constant(forge, "Fake.rec"), "arg": mk}))

    export = forged(tmp_path, exports(FALSE, FALSE), edit)
    found = show(judge(FALSE, export))
    assert found is not None
    assert found["kernel"] == "rejected" or found["declarations"] == "changed"


def test_a_constructor_named_under_a_trusted_inductive_is_refused(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    def edit(forge: Forge) -> None:
        nat = forge.name("Nat")
        forge.records.append(
            {
                "inductive": {
                    "types": [],
                    "recs": [],
                    "ctors": [
                        {
                            "name": forge.name("Nat.bad"),
                            "levelParams": [],
                            "type": forge.expr(const={"name": nat, "us": []}),
                            "induct": nat,
                            "cidx": 2,
                            "numParams": 0,
                            "numFields": 0,
                            "isUnsafe": False,
                        }
                    ],
                }
            }
        )

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    found = show(judge(EQ, export))
    assert found is not None
    assert found != OK


@pytest.mark.parametrize("owners", ["none", "unrelated"])
def test_a_recursor_in_a_record_without_its_inductive_is_refused(
    exports: Build, judge: Judge, tmp_path: Path, owners: str
) -> None:
    def edit(forge: Forge) -> None:
        nat = forge.name("Nat")
        shown = forge.expr(const={"name": nat, "us": []})
        rec = {
            "name": forge.name("Nat.bad_rec"),
            "levelParams": [],
            "type": shown,
            "all": [nat],
            "numParams": 0,
            "numIndices": 0,
            "numMotives": 1,
            "numMinors": 1,
            "rules": [],
            "k": False,
            "isUnsafe": False,
        }
        if owners == "unrelated":
            forge.inductive(["Other"], [("Other.mk", "Other")], [], shown)["recs"].append(rec)
        else:
            forge.records.append({"inductive": {"types": [], "ctors": [], "recs": [rec]}})

    export = forged(tmp_path, exports(EQ, EQ_PROOF), edit)
    found = show(judge(EQ, export))
    assert found is not None
    assert found != OK


def test_a_leading_blank_line_does_not_let_a_candidate_leave_out_the_meta_line(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    lines = exports(EQ, EQ_PROOF).read_bytes().splitlines(keepends=True)
    bare = tmp_path / "bare.export"
    bare.write_bytes(b"\n" + b"".join(lines[1:]))
    assert show(judge(EQ, bare)) == {"export": "malformed"}


def test_a_leading_blank_line_before_the_meta_line_is_skipped(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    padded = tmp_path / "padded.export"
    padded.write_bytes(b"\n\n" + exports(EQ, EQ_PROOF).read_bytes())
    assert show(judge(EQ, padded)) == OK


def test_an_export_in_another_format_version_is_refused(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    lines = exports(EQ, EQ_PROOF).read_text().splitlines(keepends=True)
    meta = json.loads(lines[0])
    meta["meta"]["format"]["version"] = "3.0.0"
    other = tmp_path / "other.export"
    other.write_text(json.dumps(meta) + "\n" + "".join(lines[1:]))
    assert show(judge(EQ, other)) == {"export": "malformed"}


MATHLIB = "import Mathlib\n\ntheorem two_eq : (2 : Nat) = 2 := by\n  sorry\n"
MATHLIB_PROOF = "import Mathlib\n\ntheorem two_eq : (2 : Nat) = 2 := rfl\n"
DEEP = [
    "MeasureTheory.integral",
    "NumberField.RingOfIntegers",
    "Complex.exp",
    "AlgebraicGeometry.Scheme",
    "CategoryTheory.Limits.HasLimits",
    "Matrix.det",
    "ModularForm.eisensteinSeries_SIF",
    "Polynomial.aeval",
    "ProbabilityTheory.variance",
    "MeasureTheory.Measure.map",
    "Equiv.Perm.sign",
    "InnerProductSpace",
    "SimplexCategory",
    "TopologicalSpace.Opens",
    "LinearMap.det",
    "Real.cos",
    "FirstOrder.Language.Theory",
    "Subgroup.zpowers",
    "SimplicialObject",
    "MvPolynomial.aeval",
]


@pytest.mark.lean_mathlib
def test_a_candidate_that_names_deep_mathlib_constants_gets_a_verdict_not_an_image_fault(
    exports: Build, judged: Judged, tmp_path: Path
) -> None:
    def edit(forge: Forge) -> None:
        prop = forge.expr(sort=0)
        for text in DEEP:
            forge.append(
                "axiom",
                {
                    "name": forge.name(text),
                    "levelParams": [],
                    "type": prop,
                    "isUnsafe": False,
                },
            )

    export = forged(tmp_path, exports(MATHLIB, MATHLIB_PROOF), edit)
    step, found = judged(MATHLIB, export)
    print("VERDICT", step, found)
    assert step.ended.value == "passed"
    assert found is not None
    assert found != OK


BLACKBOARD = "def \U0001d538 : Nat := 1\n\n"
REDEFINED = "def \U0001d538 : Nat := 2\n\ntheorem two_eq : (2 : Nat) = 2 := by\n  have _ : \U0001d538 = 2 := rfl\n  rfl\n"
SAME = (
    BLACKBOARD + "theorem two_eq : (2 : Nat) = 2 := by\n  have _ : \U0001d538 = 1 := rfl\n  rfl\n"
)


def test_a_candidate_that_redefines_a_trusted_name_with_a_non_bmp_letter_is_refused(
    exports: Build, judge: Judge
) -> None:
    trusted = BLACKBOARD + EQ
    found = show(judge(trusted, exports(trusted, REDEFINED)))
    assert found is not None
    assert found["declarations"] == "changed"


def test_an_honest_candidate_that_uses_a_trusted_non_bmp_name_passes(
    exports: Build, judge: Judge
) -> None:
    trusted = BLACKBOARD + EQ
    assert show(judge(trusted, exports(trusted, SAME))) == OK


def image_export(sandbox: DockerSandbox, module: str, names: list[list[str | int]]) -> list[str]:
    """The lines relay-export writes in the image for `names` of `module`."""
    with tempfile.TemporaryDirectory(prefix="export-") as scratch:
        root = Path(scratch)
        listing = root / "names.json"
        listing.write_text(json.dumps(names), encoding="utf-8")
        work, out = root / "work", root / "out"
        work.mkdir()
        out.mkdir()
        finished = sandbox.run_finished(
            ["sh", "-c", f"relay-export {module} /relay/in/names.json > /relay/out/result"],
            work,
            env={"LANG": "C.UTF-8"},
            files={"names.json": listing},
            out=out,
            gateway_port=None,
            timeout_seconds=120,
            log=root / "log",
        )
        assert finished.status == 0
        return (out / "result").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("name", [["Nat", "succ"], ["Nat", "rec"], ["Nat"]])
def test_the_trusted_exporter_resolves_a_constructor_or_a_recursor_to_its_inductive_block(
    attack_sandbox: DockerSandbox, name: list[str | int]
) -> None:
    lines = image_export(attack_sandbox, "Init", [name])
    blocks = [json.loads(line) for line in lines if line.startswith('{"inductive"')]
    assert len(blocks) == 1
    assert {t["name"] for t in blocks[0]["inductive"]["types"]}


def test_the_trusted_exporter_skips_a_name_the_module_lacks(
    attack_sandbox: DockerSandbox,
) -> None:
    lines = image_export(attack_sandbox, "Init", [["No", "Such", "Thing"]])
    assert len(lines) == 1
    assert lines[0].startswith('{"meta"')
