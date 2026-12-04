"""The pool arithmetic and the rule for which tasks can escalate."""

import pytest

from relay_domain.escalation import EscalatedTask, PoolStanding, pool_standing
from relay_domain.routes import (
    GROUNDED_WRITING,
    SMALL_CODE,
    STANDARD_CODE,
    TOP_CODE,
    can_escalate,
    escalation_refusal,
)

USD = 10**9


def stand(pool: int, budget: int, *tasks: EscalatedTask) -> PoolStanding:
    return pool_standing(pool * USD // 100, budget * USD // 100, tasks)


def test_a_finished_task_commits_what_it_spent_up_to_one_task_budget() -> None:
    got = stand(600, 400, EscalatedTask(True, 350 * USD // 100))
    assert got == PoolStanding(3_500_000_000, 2_500_000_000, False, False)
    assert stand(600, 400, EscalatedTask(True, 900 * USD // 100)).committed_nanos == 4 * USD


def test_tasks_still_running_commit_a_whole_budget_each() -> None:
    got = stand(1000, 400, EscalatedTask(False, 0), EscalatedTask(False, 0))
    assert got == PoolStanding(8 * USD, 2 * USD, False, False)
    assert stand(1200, 400, EscalatedTask(False, 0), EscalatedTask(False, 0)).can_escalate


def test_held_funds_are_part_of_what_a_finished_task_spent() -> None:
    assert stand(600, 400, EscalatedTask(True, 3 * USD)).free_nanos == 3 * USD


def test_a_spend_that_cannot_be_read_leaves_no_figure_and_no_room() -> None:
    got = stand(2400, 400, EscalatedTask(False, 0), EscalatedTask(True, None))
    assert got == PoolStanding(None, None, False, False)


def test_free_is_never_negative_and_the_pool_says_it_is_over_committed() -> None:
    got = stand(600, 400, EscalatedTask(False, 0), EscalatedTask(False, 0))
    assert (got.committed_nanos, got.free_nanos, got.over_committed) == (8 * USD, 0, True)


def test_one_more_task_fits_exactly_when_the_pool_holds_its_whole_budget() -> None:
    assert stand(800, 400, EscalatedTask(True, 4 * USD)).can_escalate
    assert not stand(799, 400, EscalatedTask(True, 4 * USD)).can_escalate


@pytest.mark.parametrize(
    ("policy", "to", "can"),
    [
        (SMALL_CODE, TOP_CODE, True),
        (STANDARD_CODE, TOP_CODE, True),
        (SMALL_CODE, STANDARD_CODE, True),
        (TOP_CODE, TOP_CODE, False),
        (TOP_CODE, STANDARD_CODE, False),
        (GROUNDED_WRITING, TOP_CODE, False),
        (STANDARD_CODE, GROUNDED_WRITING, False),
    ],
)
def test_only_a_code_tier_strictly_cheaper_than_the_target_escalates(
    policy: str, to: str, can: bool
) -> None:
    assert can_escalate(policy, to) is can
    assert (escalation_refusal(policy, to) is None) is can


def test_each_refusal_gives_its_reason() -> None:
    assert escalation_refusal(TOP_CODE, TOP_CODE) == f"already runs on {TOP_CODE}"
    assert escalation_refusal(TOP_CODE, STANDARD_CODE) == (
        f"runs on {TOP_CODE}, dearer than {STANDARD_CODE}"
    )
    assert escalation_refusal(GROUNDED_WRITING, TOP_CODE) == (
        f"runs on {GROUNDED_WRITING}, which is not a code tier"
    )
