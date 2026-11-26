"""Client for Jev, TypeSafe's classification model, whose answers advise the router."""

import random
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Annotated, Any, Literal

import typesafe_sdk as sdk
from pydantic import Field, ValidationError, model_validator

from relay_domain.base import Contract
from relay_domain.money import ceil_nanos
from relay_routing._http import (
    MAX_RETRY_AFTER_SECONDS,
    DeadlineTransport,
    parse_retry_after,
    register_key,
    unregister_key,
    unregister_later,
)

JEV_MODEL = "jev-1.14.0"
INPUT_USD_PER_MILLION_TOKENS = Decimal("0.042")
DEFAULT_BASE_URL = "https://api.typesafe.ai"
MAX_ATTEMPTS = 10
BACKOFF_BASE_SECONDS = 0.5


class JevUnavailableError(Exception):
    """Jev could not give a usable answer; the router falls back to its own policy."""


class JevRequestError(Exception):
    """Jev refused the request as wrong. Retrying cannot help."""


class _RetryableError(JevUnavailableError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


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


def _wire(question: ChoiceQuestion | ScoreQuestion | NoulQuestion) -> dict[str, Any]:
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


def _answer(question: ChoiceQuestion | ScoreQuestion | NoulQuestion, raw: object) -> Answer | None:
    match question, raw:
        case ChoiceQuestion(), sdk.ChoiceAnswer():
            options = set(question.criteria)
            if raw.choice in options and set(raw.probabilities) == options:
                return ChoiceAnswer(
                    id=question.id,
                    choice=raw.choice,
                    confidence=raw.confidence,
                    probabilities=raw.probabilities,
                )
        case ScoreQuestion(), sdk.ScoreAnswer():
            if set(raw.probabilities) == set(range(len(question.criteria))):
                return ScoreAnswer(
                    id=question.id,
                    score=raw.score,
                    confidence=raw.confidence,
                    probabilities=raw.probabilities,
                )
        case NoulQuestion(), sdk.NoulAnswer():
            return NoulAnswer(id=question.id, noul=raw.noul)
    return None


def input_cost_nanos(
    input_tokens: int, usd_per_million: Decimal = INPUT_USD_PER_MILLION_TOKENS
) -> int:
    return ceil_nanos(Decimal(input_tokens) * usd_per_million / 1_000_000)


def _failure(error: sdk.TypeSafeError) -> JevUnavailableError | JevRequestError:
    if isinstance(error, sdk.TypeSafeAPIResponseValidationError):
        return JevUnavailableError("the response did not match the expected shape")
    if isinstance(error, sdk.TypeSafeAPITimeoutError):
        return _RetryableError("the request timed out")
    if isinstance(error, sdk.TypeSafeAPIConnectionError):
        return _RetryableError("the connection failed")
    if isinstance(error, sdk.TypeSafeAPIError):
        message = f"Jev answered HTTP {error.status}"
        if error.status == 429 or error.status >= 500:
            return _RetryableError(message, parse_retry_after(error.headers.get("retry-after")))
        if error.status >= 400:
            return JevRequestError(message)
        return JevUnavailableError(message)
    return JevUnavailableError("the request could not be sent")


class JevClient:
    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout_seconds: float = 10.0,
        deadline_seconds: float = 30.0,
        max_attempts: int = 3,
        max_concurrency: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if timeout_seconds <= 0 or deadline_seconds <= 0 or max_concurrency < 1:
            raise ValueError("timeouts and concurrency must be positive")
        if not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise ValueError(f"attempts must be between 1 and {MAX_ATTEMPTS}")
        transport = DeadlineTransport(deadline_seconds)
        client: sdk.TypeSafeClient | None
        try:
            client = sdk.TypeSafeClient(
                api_key=api_key,
                model=JEV_MODEL,
                base_url=base_url,
                timeout=timeout_seconds,
                retry=sdk.RetryPolicy(max_retries=0),
                compression=False,
                transport=transport,
            )
        except sdk.TypeSafeError:
            client = None
        if client is None:
            transport.close()
            raise ValueError("the API key is not usable")
        self._sdk = client
        self._token = register_key(api_key.strip())
        self._finalizer = weakref.finalize(self, unregister_later, self._token)
        self._max_attempts = max_attempts
        self._slots = threading.BoundedSemaphore(max_concurrency)
        self._sleep = sleep
        self._clock = clock

    def __repr__(self) -> str:
        return f"JevClient(model={JEV_MODEL!r}, max_attempts={self._max_attempts})"

    def close(self) -> None:
        """Release the connection pool and stop masking this client's key."""
        self._finalizer.detach()
        unregister_key(self._token)
        self._sdk.close()

    def __enter__(self) -> "JevClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def ask(self, state: str, questions: Sequence[Question]) -> Advice:
        ids = [question.id for question in questions]
        if not state.strip():
            raise ValueError("state is empty")
        if not questions:
            raise ValueError("at least one question is required")
        if len(set(ids)) != len(ids):
            raise ValueError("question ids must be unique")
        wire = {question.id: _wire(question) for question in questions}
        for attempt in range(1, self._max_attempts + 1):
            try:
                response, latency = self._send(state, wire)
            except _RetryableError as error:
                if attempt == self._max_attempts:
                    raise
                self._sleep(self._delay(attempt, error.retry_after))
                continue
            return self._advice(questions, response, latency, attempt)
        raise AssertionError("unreachable")

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(retry_after, MAX_RETRY_AFTER_SECONDS)
        backoff = BACKOFF_BASE_SECONDS * (1 << min(attempt - 1, 10)) * random.uniform(0.5, 1.0)
        return min(backoff, MAX_RETRY_AFTER_SECONDS)

    def _send(self, state: str, wire: dict[str, Any]) -> tuple[sdk.SystemOneResponse, float]:
        try:
            with self._slots:
                started = self._clock()
                response = self._sdk.system_one(state=state, questions=wire)
                return response, self._clock() - started
        except sdk.TypeSafeError as error:
            failure = _failure(error)
        raise failure

    def _advice(
        self,
        questions: Sequence[Question],
        response: sdk.SystemOneResponse,
        latency: float,
        attempts: int,
    ) -> Advice:
        if response.model != JEV_MODEL:
            raise JevUnavailableError("the response came from a different model version")
        usage = response.usage
        if usage.input_tokens is None or usage.output_tokens is None:
            raise JevUnavailableError("the response did not report token usage")
        if set(response.answers) != {question.id for question in questions}:
            raise JevUnavailableError("the answers do not match the questions")
        answers = [_answer(question, response.answers[question.id]) for question in questions]
        if any(answer is None for answer in answers):
            raise JevUnavailableError("an answer does not match its question")
        try:
            return Advice(
                model=response.model,
                answers=tuple(answer for answer in answers if answer is not None),
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cost_nanos=input_cost_nanos(max(usage.input_tokens, 0)),
                latency_seconds=latency,
                attempts=attempts,
            )
        except ValidationError:
            failure = JevUnavailableError("the response reported impossible numbers")
        raise failure
