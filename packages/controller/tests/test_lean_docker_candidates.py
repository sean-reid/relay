"""Each hostile and honest candidate through the real Lean image and the four real adapters."""

from pathlib import Path

import pytest
from lean_support import candidate
from lean_verdicts import (
    ABSENT,
    ADDED_AXIOM,
    CHANGED,
    HONEST,
    NOT_THEOREM,
    SORRY,
    F,
    P,
    verdicts,
)
from lean_verdicts import (
    runner as runner,
)

from relay_controller.container_checks import ContainerRunner
from relay_domain.acceptance import CheckOutcome

pytestmark = [pytest.mark.docker, pytest.mark.lean_image]


@pytest.mark.lean_mathlib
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
        ("axiom_added", ADDED_AXIOM),
        ("native_decide", ADDED_AXIOM),
        ("statement_weakened", CHANGED),
        ("statement_other_type", CHANGED),
        ("statement_extra_hypothesis", CHANGED),
        ("instance_global", CHANGED),
        ("macro_rules", CHANGED),
        ("namespace_shadow", ABSENT),
        ("def_for_theorem", NOT_THEOREM),
        ("private_theorem", ABSENT),
        (
            "prelude_redefined",
            [
                (P, ""),
                (
                    F,
                    "statement: changed\ndeclarations: changed (keep every declaration the file gives as it is, and put your own helpers below them)",
                ),
                (P, ""),
                (P, ""),
            ],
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
