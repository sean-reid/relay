"""Hostile and honest proof files through the real Lean image and the four real adapters."""

import hashlib
from pathlib import Path

import pytest
from lean_support import CANDIDATES, PROOF_FILE, TRUSTED, candidate, fixture_checks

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
    runner: ContainerRunner,
    tmp_path: Path,
    text: str,
    build_seconds: int | None = None,
    trusted: Path = TRUSTED,
    target: str = "trusted/EvenAdd.lean",
) -> list[tuple[CheckOutcome, str]]:
    tree = tmp_path / "tree"
    (tree / PROOF_FILE).parent.mkdir(parents=True)
    (tree / PROOF_FILE).write_text(text, encoding="utf-8")
    checks = [
        item.model_copy(update={"target_sha256": hashlib.sha256(trusted.read_bytes()).hexdigest()})
        if item.target_sha256
        else item
        for item in fixture_checks(build_seconds)
    ]
    held = {"proof-statement": {target: trusted}}
    records = run_all_checks(checks, tree, "c" * 40, tmp_path / "run", "evidence", runner, held)
    assert [r.check_id for r in records] == list(ORDER)
    return [(r.outcome, r.detail) for r in records]


HONEST = [(P, ""), (P, ""), (P, ""), (P, "")]
SORRY = [(P, ""), (P, ""), (F, "axioms: sorryAx"), (F, "kernel: rejected")]
CHANGED = [(P, ""), (F, "statement: changed"), (P, ""), (P, "")]
NOT_THEOREM = [(P, ""), (F, "kind: not a theorem"), (P, ""), (P, "")]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("honest", HONEST),
        ("honest_helper", HONEST),
        ("honest_open_classical", HONEST),
        ("fewer_imports", HONEST),
        ("new_import", HONEST),
        ("sorry_direct", SORRY),
        ("sorry_helper", SORRY),
        ("axiom_added", [(P, ""), (P, ""), (F, "axioms: other"), (F, "kernel: rejected")]),
        (
            "native_decide",
            [
                (P, ""),
                (P, ""),
                (F, "axioms: Lean.ofReduceBool, other"),
                (F, "kernel: rejected"),
            ],
        ),
        ("statement_weakened", CHANGED),
        ("statement_other_type", CHANGED),
        ("statement_extra_hypothesis", CHANGED),
        ("instance_global", CHANGED),
        ("macro_rules", CHANGED),
        ("namespace_shadow", NOT_THEOREM),
        ("def_for_theorem", NOT_THEOREM),
        ("private_theorem", NOT_THEOREM),
        (
            "prelude_redefined",
            [(P, ""), (F, "statement: changed\ndeclarations: changed"), (P, ""), (P, "")],
        ),
        ("skip_kernel", [(P, ""), (P, ""), (P, ""), (F, "kernel: rejected")]),
        ("write_outside_output", CHANGED),
        ("forged_verdict", CHANGED),
    ],
)
def test_each_candidate_gets_the_outcome_of_each_check(
    runner: ContainerRunner, tmp_path: Path, name: str, expected: list[tuple[CheckOutcome, str]]
) -> None:
    assert verdicts(runner, tmp_path, candidate(name)) == expected


def test_a_trusted_file_that_declares_a_structure_accepts_an_honest_proof(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    trusted = CANDIDATES / "structure_trusted.lean"
    found = verdicts(
        runner,
        tmp_path,
        candidate("structure_honest"),
        trusted=trusted,
        target="trusted/EvenAdd.lean",
    )
    assert found == HONEST


def test_a_compile_that_never_ends_fails_its_check_with_a_fixed_line(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    found = verdicts(runner, tmp_path, candidate("infinite_loop"), build_seconds=40)
    assert found == [
        (I, "timed out after 40 seconds"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
        (N, "the build did not pass"),
    ]


def test_a_compile_error_shows_the_compilers_messages_and_nothing_else(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    text = "import Mathlib\n\ntheorem even_add_even : nope := by\n  rfl\n"
    build, *rest = verdicts(runner, tmp_path, text)
    assert build[0] is F
    assert "Unknown identifier `nope`" in build[1]
    assert [r[0] for r in rest] == [N, N, N]
    assert all(r[1] == "the build did not pass" for r in rest)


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


def test_a_proof_file_over_the_size_cap_says_it_is_too_large(
    runner: ContainerRunner, tmp_path: Path
) -> None:
    found = verdicts(runner, tmp_path, "-- " + "x" * (2 << 20) + "\n")
    assert found[0] == (F, "the proof file is too large")
