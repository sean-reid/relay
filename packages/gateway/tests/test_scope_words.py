"""Every scope a binding draws on is one the owner's words and the escalation rule recognise."""

import pytest

from relay_domain.scopes import budget_words, is_own_budget
from relay_gateway.admission import AttemptBinding


def binding(rung: int) -> AttemptBinding:
    return AttemptBinding(
        run_id="r1",
        task_id="api",
        attempt_id="api-1",
        month="2026-11",
        model="standard",
        max_output_tokens=1000,
        rung=rung,
    )


@pytest.mark.parametrize(
    ("rung", "words", "own"),
    [
        (
            0,
            ["the month's budget", "the run's budget", "the task's budget", "the task's budget"],
            [False, False, True, True],
        ),
        (
            1,
            [
                "the month's budget",
                "the escalation pool",
                "the escalated task's budget",
                "the task's budget",
            ],
            [False, False, False, True],
        ),
    ],
)
def test_each_scope_of_a_binding_has_words_and_only_the_tasks_own_budget_is_own(
    rung: int, words: list[str], own: list[bool]
) -> None:
    scopes = binding(rung).scopes
    assert [budget_words(scope) for scope in scopes] == words
    assert [is_own_budget(scope) for scope in scopes] == own


def test_a_scope_nothing_knows_has_no_words_and_is_not_own() -> None:
    assert budget_words("shared:r1") is None
    assert budget_words(None) is None
    assert not is_own_budget(None)
