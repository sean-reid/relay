"""Proofs and forged exports that lean on what the kernel is not asked about, against the image."""

from collections.abc import Callable
from pathlib import Path

import pytest
from lean_attack_support import OK, Verdict, forged
from lean_forge import Forge, read_records, write_records
from lean_support import CANDIDATES, candidate

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]

Build = Callable[[str, str], Path]
Judge = Callable[[str, Path], Verdict | None]
UNSAFE_HELPER = Path(__file__).parent / "lean_exports" / "unsafe_helper.ndjson"
TRIVIAL = (CANDIDATES / "unsafe_constant_trusted.lean").read_text(encoding="utf-8")
PRIVATE = (CANDIDATES / "private_statement_trusted.lean").read_text(encoding="utf-8")
EQ_TRUSTED = "theorem two_eq : (2 : Nat) = 2 := by\n  sorry\n"


def helper_export(tmp_path: Path, unsafe: bool) -> Path:
    """An export of `theorem t : True := helperX` where `helperX` is an opaque constant that is
    unsafe or not, and the same in every other way."""
    records = read_records(UNSAFE_HELPER)
    for item in records:
        if "opaque" in item:
            item["opaque"]["isUnsafe"] = unsafe
    return write_records(tmp_path / f"helper-{unsafe}.export", records)


def test_an_unsafe_constant_in_the_proof_is_refused(judge: Judge, tmp_path: Path) -> None:
    refused = judge(TRIVIAL, helper_export(tmp_path, unsafe=True))
    assert refused is not None
    assert refused["declarations"] == "changed"
    assert refused["kernel"] == "rejected"


SHARED_UNSAFE = "unsafe opaque helperX : True\n\ntheorem t : True := by\n  sorry\n"


def test_an_unsafe_opaque_the_trusted_file_also_has_is_refused_when_a_target_uses_it(
    judge: Judge, tmp_path: Path
) -> None:
    """The trusted side states helperX as unsafe too, and the candidate's export has it with the
    same name and a target's proof uses it."""
    refused = judge(SHARED_UNSAFE, helper_export(tmp_path, unsafe=True))
    assert refused is not None
    assert refused["declarations"] == "changed"
    assert refused["kernel"] == "rejected"


def test_the_same_constant_without_the_unsafe_flag_passes(judge: Judge, tmp_path: Path) -> None:
    assert judge(TRIVIAL, helper_export(tmp_path, unsafe=False)) == OK


def test_a_new_inductive_beside_an_honest_proof_is_accepted(exports: Build, judge: Judge) -> None:
    assert judge(EQ_TRUSTED, exports(EQ_TRUSTED, candidate("inductive_recursor"))) == OK


def test_a_new_inductive_with_an_altered_recursor_rule_is_rejected_by_the_checker(
    exports: Build, judge: Judge, tmp_path: Path
) -> None:
    swapped: list[str] = []

    def edit(forge: Forge) -> None:
        mine, recursor = forge.name("Mine"), forge.name("Mine.rec")
        for item in forge.records:
            body = item.get("inductive")
            if body is None or not any(kind["name"] == mine for kind in body["types"]):
                continue
            for rec in body["recs"]:
                if rec["name"] == recursor:
                    first, second = rec["rules"][:2]
                    first["rhs"], second["rhs"] = second["rhs"], first["rhs"]
                    swapped.append("Mine.rec")

    export = forged(tmp_path, exports(EQ_TRUSTED, candidate("inductive_recursor")), edit)
    assert swapped == ["Mine.rec"]
    found = judge(EQ_TRUSTED, export)
    assert found is not None
    assert found["kernel"] == "rejected"


def test_a_private_definition_in_the_statement_is_accepted_for_an_honest_proof(
    exports: Build, judge: Judge
) -> None:
    """The proof is compiled under the trusted file's module name, so its private `f` is the
    trusted file's."""
    assert judge(PRIVATE, exports(PRIVATE, candidate("private_statement"))) == OK
