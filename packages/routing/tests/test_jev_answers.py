import json
from decimal import Decimal

import pytest

from fake_jev import MODEL, Reply
from jev_harness import KEY, STATE, Harness, make_harness, questions
from relay_routing.jev import (
    Advice,
    ChoiceAnswer,
    ChoiceQuestion,
    JevUnavailableError,
    NoulAnswer,
    NoulQuestion,
    ScoreAnswer,
    ScoreQuestion,
    input_cost_nanos,
)

harness = pytest.fixture(make_harness)


def test_a_normal_answer_is_typed_matched_by_id_and_costed(harness: Harness) -> None:
    advice = harness.client().ask(STATE, questions())

    (sent,) = harness.fake.requests
    assert sent["path"] == "/v1/systemone"
    assert sent["headers"]["Authorization"] == f"Bearer {KEY}"
    assert sent["body"] == {
        "model": MODEL,
        "state": STATE,
        "questions": {
            "type": {
                "type": "choice",
                "instructions": "Task type?",
                "criteria": {"feat": "new behavior", "fix": None},
            },
            "reasoning": {"type": "score", "criteria": ["low", "medium", "high"]},
            "ambiguous": {"type": "noul", "instructions": "Is it ambiguous?"},
        },
    }
    choice, score, noul = advice.answers
    assert isinstance(choice, ChoiceAnswer)
    assert (choice.id, choice.choice) == ("type", "feat")
    assert choice.probabilities == {"feat": 0.7, "fix": pytest.approx(0.3)}
    assert isinstance(score, ScoreAnswer)
    assert (score.id, score.score) == ("reasoning", 1.0)
    assert score.probabilities == {
        0: pytest.approx(1 / 3),
        1: pytest.approx(1 / 3),
        2: pytest.approx(1 / 3),
    }
    assert isinstance(noul, NoulAnswer)
    assert (noul.id, noul.noul) == ("ambiguous", 0.8)
    assert (advice.model, advice.attempts) == (MODEL, 1)
    assert (advice.input_tokens, advice.output_tokens) == (510, 7)
    assert advice.latency_seconds == 0.25
    assert harness.sleeps == []


def test_510_input_tokens_cost_21420_nanodollars(harness: Harness) -> None:
    advice = harness.client().ask(STATE, questions())
    assert advice.cost_nanos == 21420


@pytest.mark.parametrize(
    ("tokens", "nanos"), [(1, 42), (1_000_000, 42_000_000_000 // 1000), (0, 0)]
)
def test_cost_rounds_up_to_a_whole_nanodollar(harness: Harness, tokens: int, nanos: int) -> None:
    harness.fake.script(Reply(input_tokens=tokens))
    assert harness.client().ask(STATE, questions()).cost_nanos == nanos


def test_a_missing_answer_is_unavailable(harness: Harness) -> None:
    harness.fake.script(Reply(drop_answers=1))
    with pytest.raises(JevUnavailableError, match="do not match"):
        harness.client().ask(STATE, questions())


def test_an_answer_of_the_wrong_kind_is_unavailable(harness: Harness) -> None:
    swapped = (
        b'{"model": "jev-1.14.0", "usage": {"input_tokens": 5, "output_tokens": 1},'
        b' "answers": {"type": {"type": "noul", "noul": 0.5},'
        b' "reasoning": {"type": "noul", "noul": 0.5}, "ambiguous": {"type": "noul", "noul": 0.5}}}'
    )
    harness.fake.script(Reply(body=swapped))
    with pytest.raises(JevUnavailableError, match="answer does not match"):
        harness.client().ask(STATE, questions())


def test_an_answer_for_an_unknown_id_is_unavailable(harness: Harness) -> None:
    extra = (
        b'{"model": "jev-1.14.0", "usage": {"input_tokens": 5, "output_tokens": 1},'
        b' "answers": {"a": {"type": "noul", "noul": 0.5}, "b": {"type": "noul", "noul": 0.5}}}'
    )
    harness.fake.script(Reply(body=extra))
    with pytest.raises(JevUnavailableError, match="do not match"):
        harness.client().ask(STATE, [NoulQuestion(id="a", instructions="x?")])


@pytest.mark.parametrize("field", ["input_tokens", "output_tokens"])
def test_negative_token_counts_are_unavailable(harness: Harness, field: str) -> None:
    counts = (-4, 3) if field == "input_tokens" else (4, -3)
    body = json.dumps(
        {
            "model": MODEL,
            "usage": {"input_tokens": counts[0], "output_tokens": counts[1]},
            "answers": {"a": {"type": "noul", "noul": 0.5}},
        }
    ).encode()
    harness.fake.script(Reply(body=body))
    with pytest.raises(JevUnavailableError, match="impossible"):
        harness.client().ask(STATE, [NoulQuestion(id="a", instructions="x?")])


def test_advice_refuses_negative_numbers() -> None:
    fields: dict[str, object] = {"model": MODEL, "answers": (), "input_tokens": 1}
    fields |= {"output_tokens": 1, "cost_nanos": 1, "latency_seconds": 0.0, "attempts": 1}
    Advice(**fields)
    for name in ("input_tokens", "output_tokens", "cost_nanos", "latency_seconds"):
        with pytest.raises(ValueError, match="greater than or equal"):
            Advice(**{**fields, name: -1})


@pytest.mark.parametrize(
    ("tokens", "price", "nanos"),
    [(1, "0.0415", 42), (3, "0.0415", 125), (2, "0.0415", 83), (1, "0.0001", 1), (0, "0.0415", 0)],
)
def test_cost_rounds_up_when_the_rate_is_not_whole_nanodollars(
    tokens: int, price: str, nanos: int
) -> None:
    assert input_cost_nanos(tokens, Decimal(price)) == nanos


def answer_body(answer: dict[str, object]) -> bytes:
    return json.dumps(
        {
            "model": MODEL,
            "usage": {"input_tokens": 5, "output_tokens": 1},
            "answers": {"q": answer},
        }
    ).encode()


CHOICE: dict[str, object] = {"type": "choice", "choice": "feat", "confidence": 0.9}


@pytest.mark.parametrize(
    "answer",
    [
        {**CHOICE, "choice": "docs", "probabilities": {"feat": 0.5, "fix": 0.5}},
        {**CHOICE, "probabilities": {"feat": 0.9}},
        {**CHOICE, "probabilities": {"feat": 0.5, "fix": 0.3, "docs": 0.2}},
        {**CHOICE, "probabilities": {"feat": 0.5, "other": 0.5}},
    ],
)
def test_a_choice_outside_its_criteria_is_unavailable(
    harness: Harness, answer: dict[str, object]
) -> None:
    harness.fake.script(Reply(body=answer_body(answer)))
    question = ChoiceQuestion(id="q", criteria={"feat": None, "fix": None})
    with pytest.raises(JevUnavailableError, match="answer does not match"):
        harness.client().ask(STATE, [question])


@pytest.mark.parametrize(
    "probabilities",
    [{"0": 0.5, "1": 0.3, "2": 0.2}, {"0": 0.5, "5": 0.5}, {"0": 1.0}, {"1": 0.5, "2": 0.5}],
)
def test_score_probabilities_outside_the_rubric_are_unavailable(
    harness: Harness, probabilities: dict[str, float]
) -> None:
    answer: dict[str, object] = {
        "type": "score",
        "score": 0.5,
        "confidence": 0.5,
        "legend": {"0": "a", "1": "b"},
        "probabilities": probabilities,
    }
    harness.fake.script(Reply(body=answer_body(answer)))
    with pytest.raises(JevUnavailableError, match="answer does not match"):
        harness.client().ask(STATE, [ScoreQuestion(id="q", criteria=["a", "b"])])


SCORE: dict[str, object] = {"type": "score", "legend": {"0": "a", "1": "b"}}


@pytest.mark.parametrize(
    "answer",
    [
        {**CHOICE, "probabilities": {"feat": 0.5, "fix": 0.3}},
        {**CHOICE, "probabilities": {"feat": 0.9, "fix": 0.5}},
        {**CHOICE, "probabilities": {"feat": 1.5, "fix": -0.5}},
        {**CHOICE, "probabilities": {"feat": float("nan"), "fix": 0.5}},
        {**CHOICE, "confidence": 1.5, "probabilities": {"feat": 0.9, "fix": 0.1}},
        {**CHOICE, "confidence": -0.2, "probabilities": {"feat": 0.9, "fix": 0.1}},
        {**CHOICE, "confidence": float("nan"), "probabilities": {"feat": 0.9, "fix": 0.1}},
    ],
)
def test_a_choice_with_out_of_range_numbers_is_unavailable(
    harness: Harness, answer: dict[str, object]
) -> None:
    harness.fake.script(Reply(body=answer_body(answer)))
    question = ChoiceQuestion(id="q", criteria={"feat": None, "fix": None})
    with pytest.raises(JevUnavailableError):
        harness.client().ask(STATE, [question])


@pytest.mark.parametrize(
    "answer",
    [
        {**SCORE, "score": 1.5, "confidence": 0.5, "probabilities": {"0": 0.5, "1": 0.5}},
        {**SCORE, "score": -0.5, "confidence": 0.5, "probabilities": {"0": 0.5, "1": 0.5}},
        {**SCORE, "score": float("nan"), "confidence": 0.5, "probabilities": {"0": 0.5, "1": 0.5}},
        {**SCORE, "score": 0.5, "confidence": 2.0, "probabilities": {"0": 0.5, "1": 0.5}},
        {**SCORE, "score": 0.5, "confidence": 0.5, "probabilities": {"0": 0.2, "1": 0.2}},
        {**SCORE, "score": 0.5, "confidence": 0.5, "probabilities": {"0": 1.4, "1": -0.4}},
    ],
)
def test_a_score_with_out_of_range_numbers_is_unavailable(
    harness: Harness, answer: dict[str, object]
) -> None:
    harness.fake.script(Reply(body=answer_body(answer)))
    with pytest.raises(JevUnavailableError):
        harness.client().ask(STATE, [ScoreQuestion(id="q", criteria=["a", "b"])])


@pytest.mark.parametrize("value", [-0.1, 1.1, float("nan"), float("inf")])
def test_a_noul_outside_zero_to_one_is_unavailable(harness: Harness, value: float) -> None:
    harness.fake.script(Reply(body=answer_body({"type": "noul", "noul": value})))
    with pytest.raises(JevUnavailableError):
        harness.client().ask(STATE, [NoulQuestion(id="q", instructions="x?")])


def test_answers_that_round_to_two_decimals_are_accepted(harness: Harness) -> None:
    answer = {**CHOICE, "probabilities": {"feat": 0.62, "fix": 0.37}}
    harness.fake.script(Reply(body=answer_body(answer)))
    question = ChoiceQuestion(id="q", criteria={"feat": None, "fix": None})
    assert harness.client().ask(STATE, [question]).answers[0].id == "q"


def test_a_noul_question_needs_instructions_or_a_described_outcome() -> None:
    with pytest.raises(ValueError, match="instructions"):
        NoulQuestion(id="a")
