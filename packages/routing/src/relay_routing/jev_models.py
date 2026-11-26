"""Question and answer types for Jev, and the checks that keep its answers inside the contract."""

import math
from typing import Annotated, Any, Literal

import typesafe_sdk as sdk
from pydantic import Field, model_validator

from relay_domain.base import Contract

PROBABILITY_SUM_TOLERANCE = 0.05
SCORE_TOLERANCE = 1e-6


class NoulCriteria(Contract):
    true: str | None = None
    false: str | None = None


class ChoiceQuestion(Contract):
    type: Literal["choice"] = "choice"
    id: str = Field(min_length=1)
    instructions: str | None = None
    criteria: dict[str, str | None] = Field(min_length=1)


class ScoreQuestion(Contract):
    type: Literal["score"] = "score"
    id: str = Field(min_length=1)
    instructions: str | None = None
    criteria: tuple[str, ...] = Field(min_length=1)


class NoulQuestion(Contract):
    type: Literal["noul"] = "noul"
    id: str = Field(min_length=1)
    instructions: str | None = None
    criteria: NoulCriteria | None = None

    @model_validator(mode="after")
    def _described(self) -> "NoulQuestion":
        outcomes = self.criteria
        if self.instructions is None and not (outcomes and (outcomes.true or outcomes.false)):
            raise ValueError("a noul question needs instructions or a described outcome")
        return self


class ChoiceAnswer(Contract):
    type: Literal["choice"] = "choice"
    id: str
    choice: str
    confidence: float
    probabilities: dict[str, float]


class ScoreAnswer(Contract):
    type: Literal["score"] = "score"
    id: str
    score: float
    confidence: float
    probabilities: dict[int, float]


class NoulAnswer(Contract):
    type: Literal["noul"] = "noul"
    id: str
    noul: float


Question = Annotated[ChoiceQuestion | ScoreQuestion | NoulQuestion, Field(discriminator="type")]
Answer = Annotated[ChoiceAnswer | ScoreAnswer | NoulAnswer, Field(discriminator="type")]


class Advice(Contract):
    model: str
    answers: tuple[Answer, ...]
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_nanos: int = Field(ge=0)
    latency_seconds: float = Field(ge=0)
    attempts: int = Field(ge=1)


def to_wire(question: ChoiceQuestion | ScoreQuestion | NoulQuestion) -> dict[str, Any]:
    wire: dict[str, Any] = {"type": question.type}
    if question.instructions is not None:
        wire["instructions"] = question.instructions
    if isinstance(question, ChoiceQuestion):
        wire["criteria"] = dict(question.criteria)
    elif isinstance(question, ScoreQuestion):
        wire["criteria"] = list(question.criteria)
    elif question.criteria is not None:
        wire["criteria"] = question.criteria.model_dump(exclude_none=True)
    return wire


def _unit(*values: float) -> bool:
    return all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in values)


def _distribution(probabilities: dict[Any, float]) -> bool:
    values = list(probabilities.values())
    return _unit(*values) and abs(sum(values) - 1.0) <= PROBABILITY_SUM_TOLERANCE


def to_answer(
    question: ChoiceQuestion | ScoreQuestion | NoulQuestion, raw: object
) -> Answer | None:
    """The typed answer, or None when it is the wrong kind or breaks the question's contract."""
    match question, raw:
        case ChoiceQuestion(), sdk.ChoiceAnswer():
            options = set(question.criteria)
            if (
                raw.choice in options
                and set(raw.probabilities) == options
                and _distribution(raw.probabilities)
                and _unit(raw.confidence)
            ):
                return ChoiceAnswer(
                    id=question.id,
                    choice=raw.choice,
                    confidence=raw.confidence,
                    probabilities=raw.probabilities,
                )
        case ScoreQuestion(), sdk.ScoreAnswer():
            top = len(question.criteria) - 1
            if (
                set(raw.probabilities) == set(range(top + 1))
                and _distribution(raw.probabilities)
                and _unit(raw.confidence)
                and math.isfinite(raw.score)
                and -SCORE_TOLERANCE <= raw.score <= top + SCORE_TOLERANCE
            ):
                return ScoreAnswer(
                    id=question.id,
                    score=raw.score,
                    confidence=raw.confidence,
                    probabilities=raw.probabilities,
                )
        case NoulQuestion(), sdk.NoulAnswer():
            if _unit(raw.noul):
                return NoulAnswer(id=question.id, noul=raw.noul)
    return None
