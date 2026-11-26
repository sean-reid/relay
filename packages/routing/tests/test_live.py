"""Metered check against the real Jev API. Run with RELAY_LIVE=1 and TYPESAFE_API_KEY set."""

import os

import pytest

from relay_routing.jev import (
    JEV_MODEL,
    ChoiceAnswer,
    ChoiceQuestion,
    JevClient,
    NoulAnswer,
    NoulQuestion,
    ScoreAnswer,
    ScoreQuestion,
)

pytestmark = pytest.mark.skipif(
    not (os.environ.get("RELAY_LIVE") and os.environ.get("TYPESAFE_API_KEY")),
    reason="live provider checks are opt-in",
)

STATE = (
    "Task: the nightly export job times out once the orders table passes two million rows. "
    "Add keyset pagination to the exporter, keep the CSV format unchanged, and add a test "
    "that exports 5,000 generated rows."
)


def test_one_question_of_each_kind_is_answered_cheaply() -> None:
    client = JevClient(os.environ["TYPESAFE_API_KEY"])
    advice = client.ask(
        STATE,
        [
            ChoiceQuestion(
                id="type",
                instructions="What kind of change is this?",
                criteria={"feat": "new behavior", "fix": "repairs a defect", "refactor": None},
            ),
            ScoreQuestion(
                id="reasoning",
                instructions="How much reasoning does this task need?",
                criteria=["none", "some", "a lot"],
            ),
            NoulQuestion(id="ambiguous", instructions="Is the task ambiguous?"),
        ],
    )
    kinds = [type(answer) for answer in advice.answers]
    print(
        f"\nlive: in={advice.input_tokens} out={advice.output_tokens} "
        f"latency={advice.latency_seconds:.3f}s cost_nanos={advice.cost_nanos}"
    )
    assert advice.model == JEV_MODEL
    assert kinds == [ChoiceAnswer, ScoreAnswer, NoulAnswer]
    assert [answer.id for answer in advice.answers] == ["type", "reasoning", "ambiguous"]
    choice, score, noul = advice.answers
    assert isinstance(choice, ChoiceAnswer)
    assert choice.choice in {"feat", "fix", "refactor"}
    assert set(choice.probabilities) == {"feat", "fix", "refactor"}
    assert isinstance(score, ScoreAnswer)
    assert set(score.probabilities) == {0, 1, 2}
    assert isinstance(noul, NoulAnswer)
    assert 0 <= noul.noul <= 1
    assert advice.attempts == 1
    assert advice.input_tokens > 0
    assert 0 < advice.cost_nanos < 1_000_000
