"""The bound `vet` reserves for a task's wrong implementations holds for the largest record one
task can produce."""

from decimal import Decimal

import pytest

from relay_controller.vet_wrong import task_bytes
from relay_domain.vetting_wrong import (
    MAX_CHECKS,
    MAX_FILES,
    MAX_PATH_CHARS,
    WrongImplementation,
    WrongTask,
    tally,
)


def widest(checks: int, width: int) -> WrongTask:
    names = [f"c{number:03d}-" + "x" * (width - 5) for number in range(checks)]
    guards = frozenset(names[::7])
    made = []
    for number in range(3):
        rejected = tuple(names[number::3])
        passed = tuple(name for name in names if name not in rejected)[: checks // 2]
        made.append(
            WrongImplementation(
                label=f"wrong-{number + 1}",
                claim="c" * 300,
                made=True,
                detail="d" * 300,
                files=tuple("f" * MAX_PATH_CHARS for _ in range(MAX_FILES)),
                more_files=99,
                diff="p" * 500,
                turns=99,
                spent_usd=Decimal("999999999.999999999"),
                rejected_by=rejected,
                passed_by=passed,
                errored_by=tuple(name for name in names if name not in rejected + passed),
            )
        )
    return WrongTask(
        task="t" * 60,
        key="k" * 64,
        limit_usd=Decimal("999999999.999999999"),
        implementations=tuple(made),
        checks=tally(made, guards),
    )


@pytest.mark.parametrize("width", [20, 63])
@pytest.mark.parametrize("checks", [1, 5, 20, MAX_CHECKS])
def test_the_estimate_covers_the_widest_record_for_that_many_checks(
    checks: int, width: int
) -> None:
    found = widest(checks, width)
    assert len(found.model_dump_json(indent=2).encode()) <= task_bytes(checks)
