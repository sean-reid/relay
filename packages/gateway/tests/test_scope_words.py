"""Every scope a binding draws on is one the owner's words and the escalation rule recognise."""

import pytest

from relay_domain.scopes import budget_words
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
    ("rung", "words"),
    [
        (0, ["the month's budget", "the run's budget", "the task's budget", "the task's budget"]),
        (
            1,
            [
                "the month's budget",
                "the money set aside for stronger models",
                "the task's budget on the stronger model",
                "the task's budget",
            ],
        ),
    ],
)
def test_each_scope_of_a_binding_has_words(rung: int, words: list[str]) -> None:
    assert [budget_words(scope) for scope in binding(rung).scopes] == words


def test_a_scope_nothing_knows_has_no_words() -> None:
    assert budget_words("shared:r1") is None
    assert budget_words(None) is None
