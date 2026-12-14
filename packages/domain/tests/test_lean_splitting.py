import hashlib
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter
from relay_domain.lean_imports import held_landing
from relay_domain.manifest import Task, TaskKind
from relay_domain.splitting import SplitPlan, added_checks, split_problems, sub_tasks

LEAN = "lean@4.36.0"
DEFS = "def double (n : Nat) : Nat := n + n\n"
DEFS_ENTRY = {
    "module": "Lib.Defs",
    "path": "Lib/Defs.lean",
    "sha256": hashlib.sha256(DEFS.encode()).hexdigest(),
}
STATEMENT = "theorem big (n : Nat) : double n = n + n := by\n  sorry\n"
BASE = {"version": 1, "environment": LEAN, "proof_file": "Proofs/Big.lean"}
APPROVED = AcceptanceManifest.model_validate(
    {
        "schema_version": "1.0",
        "checks": [
            {"id": "big-builds", "adapter": "lean_build", "timeout_seconds": 700, **BASE},
            {
                "id": "big-statement",
                "adapter": "lean_challenge",
                "timeout_seconds": 800,
                "target": "trusted/Big.lean",
                "target_sha256": hashlib.sha256(STATEMENT.encode()).hexdigest(),
                "theorem": "big",
                "held_out": "heldout/big",
                "upstream": [DEFS_ENTRY],
                **BASE,
            },
            {
                "id": "big-axioms",
                "adapter": "lean_axioms",
                "timeout_seconds": 800,
                "allowed_axioms": ["propext"],
                **BASE,
            },
            {"id": "big-kernel", "adapter": "lean_recheck", "timeout_seconds": 800, **BASE},
        ],
    }
)
PARENT = Task.model_validate(
    {
        "id": "big",
        "kind": "lean_proof",
        "environment": LEAN,
        "goal": "Prove big.",
        "writable_paths": ["Proofs/**"],
        "model_budget_usd": "2.00",
        "route_policy": "standard-code@1",
        "trusted_target": "trusted/Big.lean",
        "acceptance_checks": ["big-builds", "big-statement", "big-axioms", "big-kernel"],
        "may_split": True,
    }
)
FIRST = "import Lib.Defs\n\ntheorem first (n : Nat) : double n = n + n := by\n  sorry\n"
SECOND = "import Proofs.First\n\ntheorem second : double 1 = 2 := by\n  sorry\n"


def lemma(name: str, statement: str, **more: Any) -> dict[str, Any]:
    return {
        "proof_file": f"Proofs/{name.title()}.lean",
        "theorem": name,
        "statement": statement,
        **more,
    }


def step(name: str, statement: str, **more: Any) -> dict[str, Any]:
    return {
        "id": name,
        "goal": f"Prove {name}.",
        "writable_paths": [f"Proofs/{name.title()}.lean"],
        "lemma": lemma(name, statement),
        **more,
    }


def plan(**changes: Any) -> SplitPlan:
    found: dict[str, Any] = {
        "parent": "big",
        "summary": "two lemmas and the join",
        "tasks": [
            step("first", FIRST),
            step("second", SECOND, depends_on=["first"]),
            {
                "id": "join",
                "goal": "Prove big from them.",
                "writable_paths": ["Proofs/Big.lean"],
                "depends_on": ["second"],
                "approved_checks": list(PARENT.acceptance_checks),
            },
        ],
    }
    found.update(changes)
    return SplitPlan.model_validate(found)


def edit(index: int, **changes: Any) -> SplitPlan:
    tasks = plan().model_dump(mode="json")["tasks"]
    tasks[index].update(changes)
    return plan(tasks=tasks)


def edit_lemma(index: int, **changes: Any) -> SplitPlan:
    tasks = plan().model_dump(mode="json")["tasks"]
    tasks[index]["lemma"].update(changes)
    return plan(tasks=tasks)


def problems(candidate: SplitPlan, taken_checks: tuple[str, ...] = ()) -> list[str]:
    return split_problems(PARENT, candidate, APPROVED, ("big",), taken_checks)


def test_a_plan_of_lemmas_and_a_join_has_no_problems() -> None:
    assert problems(plan()) == []


def test_each_lemma_gets_four_checks_that_keep_the_tasks_settings() -> None:
    found = added_checks(plan(), [APPROVED.check(each) for each in PARENT.acceptance_checks])
    assert list(found) == [
        f"big-{name}-{suffix}"
        for name in ("first", "second")
        for suffix in ("builds", "statement", "axioms", "kernel")
    ]
    statement = found["big-first-statement"]
    assert statement.adapter is CheckAdapter.LEAN_CHALLENGE
    assert statement.proof_file == "Proofs/First.lean"
    assert statement.target == "trusted/First.lean"
    assert statement.target_sha256 == hashlib.sha256(FIRST.encode()).hexdigest()
    assert statement.theorem == "first"
    assert statement.environment == LEAN
    assert statement.timeout_seconds == 800
    assert found["big-first-builds"].timeout_seconds == 700
    assert found["big-first-axioms"].allowed_axioms == ("propext",)
    assert [item.module for item in statement.upstream] == ["Lib.Defs"]
    assert statement.upstream[0].sha256 == DEFS_ENTRY["sha256"]


def test_a_lemma_that_imports_an_earlier_one_pins_that_lemmas_statement() -> None:
    found = added_checks(plan(), [APPROVED.check(each) for each in PARENT.acceptance_checks])
    upstream = found["big-second-statement"].upstream
    assert [(item.module, item.owner) for item in upstream] == [
        ("Lib.Defs", None),
        ("Proofs.First", "big-first"),
    ]
    assert upstream[1].sha256 == hashlib.sha256(FIRST.encode()).hexdigest()
    assert upstream[1].path == "Proofs/First.lean"
    assert held_landing("Proofs.First") == "trusted/upstream/Proofs/First.lean"


def test_the_sub_tasks_are_proof_tasks_and_the_join_keeps_the_approved_target() -> None:
    accepted = plan().model_copy(update={"budget_usd": PARENT.model_budget_usd})
    first, second, join = sub_tasks(PARENT, accepted)
    assert {each.kind for each in (first, second, join)} == {TaskKind.LEAN_PROOF}
    assert first.trusted_target == "trusted/First.lean"
    assert join.trusted_target == "trusted/Big.lean"
    assert first.acceptance_checks == tuple(
        f"big-first-{suffix}" for suffix in ("builds", "statement", "axioms", "kernel")
    )
    assert join.acceptance_checks == PARENT.acceptance_checks
    assert not join.may_split
    assert FIRST in first.goal
    assert "Prove first." in first.goal


def test_the_join_may_not_drop_an_approved_check() -> None:
    kept = [name for name in PARENT.acceptance_checks if name != "big-axioms"]
    (found,) = problems(edit(2, approved_checks=kept))
    assert "drops the approved checks big-axioms" in found


def test_the_join_may_not_name_a_check_that_is_not_the_tasks() -> None:
    found = problems(edit(2, approved_checks=[*PARENT.acceptance_checks, "other"]))
    assert any("names checks other" in each for each in found)


def test_a_step_may_not_carry_an_approved_check() -> None:
    found = problems(edit(0, approved_checks=["big-axioms"]))
    assert any("carries approved checks" in each for each in found)


def test_the_join_proves_no_lemma() -> None:
    found = problems(edit(2, lemma=lemma("third", "theorem third : True := by\n  sorry\n")))
    assert any("the final sub-task join proves a lemma" in each for each in found)


def test_a_lemma_may_not_allow_an_axiom_the_task_does_not() -> None:
    found = problems(edit_lemma(0, allowed_axioms=["propext", "Classical.choice"]))
    assert "big-first allows axioms the task does not" in found


def test_a_lemma_may_allow_fewer_axioms() -> None:
    narrowed = edit_lemma(0, allowed_axioms=[])
    assert problems(narrowed) == []
    found = added_checks(narrowed, [APPROVED.check(each) for each in PARENT.acceptance_checks])
    assert found["big-first-axioms"].allowed_axioms == ()


def test_a_lemma_may_not_name_the_approved_theorem() -> None:
    renamed = "import Lib.Defs\n\ntheorem big : double 2 = 4 := by\n  sorry\n"
    found = problems(edit_lemma(0, theorem="big", statement=renamed))
    assert any("lemma of sub-task first names the approved theorem" in each for each in found)


def test_a_lemma_named_inside_a_namespace_may_not_end_in_the_approved_name() -> None:
    inside = "namespace A\ntheorem big : True := by\n  sorry\nend A\n"
    found = problems(edit_lemma(0, theorem="A.big", statement=inside))
    assert any("names the approved theorem" in each for each in found)


def test_a_lemma_may_not_live_in_the_approved_proof_file() -> None:
    found = problems(edit_lemma(0, proof_file="Proofs/Big.lean"))
    assert any("may not write its own lemma file" in each for each in found)
    assert any("names the approved theorem" in each for each in found)


def test_only_the_join_may_write_the_approved_proof_file() -> None:
    found = problems(edit(0, writable_paths=["Proofs/**"]))
    assert any(
        "sub-task first may write Proofs/Big.lean, which the approved checks pin" in x
        for x in found
    )


def test_no_step_may_write_a_file_the_approved_checks_pin() -> None:
    found = problems(edit(2, writable_paths=["Proofs/Big.lean", "Lib/Defs.lean"]))
    assert any(
        "sub-task join may write Lib/Defs.lean, which the approved checks pin" in x for x in found
    )
    found = problems(edit(0, writable_paths=["Proofs/First.lean", "trusted/Big.lean"]))
    assert any("trusted/Big.lean, which the approved checks pin" in x for x in found)


def test_the_join_must_be_able_to_write_the_proof_file() -> None:
    found = problems(edit(2, writable_paths=["Proofs/Other.lean"]))
    assert any("may not write the proof file Proofs/Big.lean" in each for each in found)


def test_a_step_may_not_write_another_steps_lemma_file() -> None:
    found = problems(edit(1, writable_paths=["Proofs/Second.lean", "Proofs/First.lean"]))
    assert any("may write the lemma file Proofs/First.lean of first" in each for each in found)


def test_two_steps_may_not_prove_their_lemmas_in_one_file() -> None:
    found = problems(edit_lemma(1, proof_file="Proofs/First.lean"))
    assert any("in the same file" in each for each in found)


def test_a_statement_must_leave_exactly_its_theorem_to_sorry() -> None:
    proved = "theorem first : True := trivial\n"
    found = problems(edit_lemma(0, statement=proved))
    assert any("must leave exactly the theorem first to sorry" in each for each in found)
    two = "theorem first : True := by\n  sorry\ntheorem other : True := by\n  sorry\n"
    found = problems(edit_lemma(0, statement=two))
    assert any("must leave exactly the theorem first to sorry" in each for each in found)


def test_a_statement_may_not_import_a_file_nothing_pins() -> None:
    found = problems(
        edit_lemma(0, statement="import Lib.Other\n" + STATEMENT.replace("big", "first"))
    )
    assert any("imports Lib.Other" in each for each in found)


def test_a_statement_may_import_only_a_lemma_its_step_waits_for() -> None:
    found = problems(edit(1, depends_on=[]))
    assert any("imports Proofs.First" in each for each in found)


def test_a_lemma_check_id_may_not_be_in_use() -> None:
    found = problems(plan(), taken_checks=("big-first-kernel",))
    assert any("big-first-kernel, which is too long or in use" in each for each in found)


def test_a_proof_step_without_a_lemma_has_no_check() -> None:
    found = problems(edit(0, lemma=None))
    assert any("sub-task first has no check of its own" in each for each in found)


def test_a_proof_step_may_not_add_a_command_check() -> None:
    check = {
        "id": "extra",
        "adapter": "command",
        "version": 1,
        "environment": LEAN,
        "timeout_seconds": 30,
        "argv": ["true"],
    }
    found = problems(edit(0, added_check=check))
    assert any("adds a command check to a proof task" in each for each in found)


def test_a_code_task_may_not_name_a_lemma() -> None:
    code = PARENT.model_copy(update={"kind": TaskKind.CODE, "trusted_target": None})
    found = split_problems(code, plan(), APPROVED, ("big",))
    assert any("names a lemma, which belongs to a proof task" in each for each in found)


def test_a_plan_with_no_lemma_serializes_as_before() -> None:
    plain = edit(0, lemma=None).model_dump(mode="json")["tasks"][0]
    assert "lemma" not in plain


def test_the_approved_checks_are_never_among_the_added_ones() -> None:
    found = added_checks(plan(), [APPROVED.check(each) for each in PARENT.acceptance_checks])
    assert not set(found) & set(PARENT.acceptance_checks)


def test_a_proof_task_and_a_code_task_may_split_but_a_document_task_may_not() -> None:
    assert PARENT.may_split
    data = PARENT.model_dump(mode="json")
    code = {**data, "kind": "code", "trusted_target": None}
    assert Task.model_validate(code).may_split
    document = {**data, "kind": "documentation", "trusted_target": None}
    with pytest.raises(ValidationError, match="may split but is not a code or proof task"):
        Task.model_validate(document)


def owned(candidate: SplitPlan) -> list[str]:
    return split_problems(PARENT, candidate, APPROVED, ("big",), (), owner_approves=True)


def test_the_owner_cannot_allow_a_step_to_write_a_pinned_file() -> None:
    found = owned(edit(0, writable_paths=["Proofs/First.lean", "Proofs/Big.lean"]))
    assert any("Proofs/Big.lean, which the approved checks pin" in each for each in found)
    found = owned(edit(2, writable_paths=["Proofs/Big.lean", "Lib/Defs.lean"]))
    assert any("Lib/Defs.lean, which the approved checks pin" in each for each in found)


def test_the_owner_cannot_allow_a_lemma_to_name_the_approved_theorem() -> None:
    named = "theorem big : True := by\n  sorry\n"
    found = owned(edit_lemma(0, theorem="big", statement=named))
    assert any("names the approved theorem" in each for each in found)


def test_the_owner_cannot_allow_a_lemma_to_widen_the_axioms() -> None:
    found = owned(edit_lemma(0, allowed_axioms=["propext", "Classical.choice"]))
    assert "big-first allows axioms the task does not" in found


def test_the_owner_may_still_allow_a_path_outside_the_task() -> None:
    moved = edit(
        0,
        writable_paths=["Other/First.lean"],
        lemma=lemma("first", FIRST) | {"proof_file": "Other/First.lean"},
    )
    assert any("outside the task's paths" in each for each in problems(moved))
    assert not any("outside the task's paths" in each for each in owned(moved))


@pytest.mark.parametrize(
    "token",
    ["axiom", "macro", "elab", "syntax", "implemented_by", "initialize", "unsafe", "extern"],
)
def test_a_lemma_statement_may_not_declare_what_nobody_reviewed(token: str) -> None:
    text = f"{token} thing\n" + FIRST
    found = problems(edit_lemma(0, statement=text))
    assert any(f"uses {token}, which could carry code" in each for each in found)


def test_a_comment_or_a_string_that_names_such_a_word_is_not_a_declaration() -> None:
    text = FIRST + '-- an axiom of choice\n/- macro -/\n#eval "unsafe"\n'
    assert problems(edit_lemma(0, statement=text)) == []


def test_a_chain_of_three_lemmas_pins_each_earlier_statement_in_order() -> None:
    third = "import Proofs.Second\n\ntheorem third : double 2 = 4 := by\n  sorry\n"
    tasks = plan().model_dump(mode="json")["tasks"]
    tasks.insert(2, step("third", third, depends_on=["second"]))
    tasks[3]["depends_on"] = ["third"]
    chained = plan(tasks=tasks)
    assert problems(chained) == []
    found = added_checks(chained, [APPROVED.check(each) for each in PARENT.acceptance_checks])
    upstream = found["big-third-statement"].upstream
    assert [(item.module, item.owner) for item in upstream] == [
        ("Lib.Defs", None),
        ("Proofs.First", "big-first"),
        ("Proofs.Second", "big-second"),
    ]
    assert upstream[2].sha256 == hashlib.sha256(SECOND.encode()).hexdigest()


def test_added_checks_refuse_a_plan_whose_lemmas_cannot_be_derived() -> None:
    checks = [APPROVED.check(each) for each in PARENT.acceptance_checks]
    with pytest.raises(ValueError, match="allows axioms the task does not"):
        added_checks(edit_lemma(0, allowed_axioms=["Classical.choice"]), checks)
    with pytest.raises(ValueError, match="no approved statement check"):
        added_checks(plan(), [])
