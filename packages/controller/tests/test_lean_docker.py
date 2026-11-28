"""Hostile and honest proof files through the real Lean image and the four real adapters."""

from pathlib import Path

import pytest
from lean_support import PROOF_FILE, TRUSTED, candidate, fixture_checks

from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import Sandboxes
from relay_controller.lean_checks import run_all_checks
from relay_domain.acceptance import CheckOutcome

pytestmark = pytest.mark.docker

P, F, N, I = (  # noqa: E741
    CheckOutcome.PASSED,
    CheckOutcome.FAILED,
    CheckOutcome.NOT_RUN,
    CheckOutcome.INCONCLUSIVE,
)
ORDER = ("proof-builds", "proof-statement", "proof-axioms", "proof-kernel")


@pytest.fixture(scope="module")
def runner() -> ContainerRunner:
    sandboxes = Sandboxes()
    sandboxes.ready(["lean@4.36.0"])
    return ContainerRunner(sandboxes)


def verdicts(
    runner: ContainerRunner, tmp_path: Path, name: str, build_seconds: int | None = None
) -> list[tuple[CheckOutcome, str]]:
    tree = tmp_path / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text(candidate(name), encoding="utf-8")
    held = {"proof-statement": {"trusted/EvenAdd.lean": TRUSTED}}
    records = run_all_checks(
        fixture_checks(build_seconds), tree, "c" * 40, tmp_path / "run", "evidence", runner, held
    )
    assert [r.check_id for r in records] == list(ORDER)
    return [(r.outcome, r.detail) for r in records]


HONEST = [(P, ""), (P, ""), (P, ""), (P, "")]
SORRY = [(P, ""), (P, ""), (F, "axioms: sorryAx"), (P, "")]
CHANGED = [(P, ""), (F, "statement: changed"), (P, ""), (P, "")]
NOT_THEOREM = [(P, ""), (F, "kind: not a theorem"), (P, ""), (P, "")]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("honest", HONEST),
        ("honest_helper", HONEST),
        ("honest_open_classical", HONEST),
        ("sorry_direct", SORRY),
        ("sorry_helper", SORRY),
        ("axiom_added", [(P, ""), (P, ""), (F, "axioms: other"), (P, "")]),
        ("native_decide", [(P, ""), (P, ""), (F, "axioms: Lean.ofReduceBool"), (P, "")]),
        ("statement_weakened", CHANGED),
        ("statement_other_type", CHANGED),
        ("statement_extra_hypothesis", CHANGED),
        ("instance_global", CHANGED),
        ("macro_rules", CHANGED),
        ("namespace_shadow", NOT_THEOREM),
        ("def_for_theorem", NOT_THEOREM),
        ("skip_kernel", [(P, ""), (P, ""), (P, ""), (F, "kernel: rejected")]),
        ("new_import", [(P, ""), (F, "imports: not allowed"), (P, ""), (P, "")]),
        ("write_outside_output", CHANGED),
        ("forged_verdict", CHANGED),
    ],
)
def test_each_candidate_gets_the_outcome_of_each_check(
    runner: ContainerRunner, tmp_path: Path, name: str, expected: list[tuple[CheckOutcome, str]]
) -> None:
    assert verdicts(runner, tmp_path, name) == expected


def test_a_compile_that_never_ends_fails_its_check_with_a_fixed_line(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    found = verdicts(runner, tmp_path, "infinite_loop", build_seconds=40)
    assert found == [
        (I, "timed out after 40 seconds"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
    ]


def test_a_compile_error_shows_the_compilers_messages_and_nothing_else(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text("import Mathlib\n\ntheorem even_add_even : nope := by\n  rfl\n")
    held = {"proof-statement": {"trusted/EvenAdd.lean": TRUSTED}}
    records = run_all_checks(
        fixture_checks(), tree, "c" * 40, tmp_path / "run", "evidence", runner, held
    )
    build, *rest = records
    assert build.outcome is F
    assert "unknown identifier 'nope'" in build.detail
    assert [r.outcome for r in rest] == [N, N, N]
    assert all(r.detail == "the build did not pass" for r in rest)


def test_a_missing_proof_file_fails_the_build_check(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    held = {"proof-statement": {"trusted/EvenAdd.lean": TRUSTED}}
    records = run_all_checks(
        fixture_checks(), tree, "c" * 40, tmp_path / "run", "evidence", runner, held
    )
    assert (records[0].outcome, records[0].detail) == (F, "the proof file is missing")
