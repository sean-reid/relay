"""Client for Jev, TypeSafe's classification model, whose answers advise the router."""

import math
import random
import threading
import time
import weakref
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

import typesafe_sdk as sdk
from pydantic import ValidationError

from relay_domain.money import ceil_nanos
from relay_routing._http import (
    MAX_RETRY_AFTER_SECONDS,
    DeadlineTransport,
    parse_retry_after,
    register_key,
    unregister_key,
    unregister_later,
)
from relay_routing.jev_models import (
    Advice,
    Answer,
    ChoiceAnswer,
    ChoiceQuestion,
    NoulAnswer,
    NoulCriteria,
    NoulQuestion,
    Question,
    ScoreAnswer,
    ScoreQuestion,
    to_answer,
    to_wire,
)

__all__ = [
    "JEV_MODEL",
    "Advice",
    "Answer",
    "ChoiceAnswer",
    "ChoiceQuestion",
    "JevClient",
    "JevRequestError",
    "JevUnavailableError",
    "JevUnusableError",
    "NoulAnswer",
    "NoulCriteria",
    "NoulQuestion",
    "Question",
    "ScoreAnswer",
    "ScoreQuestion",
]

JEV_MODEL = "jev-1.14.0"
INPUT_USD_PER_MILLION_TOKENS = Decimal("0.042")
DEFAULT_BASE_URL = "https://api.typesafe.ai"
MAX_ATTEMPTS = 10
BACKOFF_BASE_SECONDS = 0.5


class JevUnavailableError(Exception):
    """Jev could not give a usable answer; the router falls back to its own policy."""


class JevUnusableError(JevUnavailableError):
    """Jev answered, but the answer breaks the contract."""


class JevRequestError(Exception):
    """Jev refused the request as wrong. Retrying cannot help. `status` is the HTTP status."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _RetryableError(JevUnavailableError):
    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class _Secret:
    """Holds the key so a traceback's frame locals show this object, not the key."""

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value

    def __repr__(self) -> str:
        return "_Secret()"

    def usable(self) -> bool:
        key = self.value.strip()
        return bool(key) and key.isascii() and key.isprintable() and " " not in key


def _positive(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number above zero")


def input_cost_nanos(
    input_tokens: int, usd_per_million: Decimal = INPUT_USD_PER_MILLION_TOKENS
) -> int:
    return ceil_nanos(Decimal(input_tokens) * usd_per_million / 1_000_000)


def _failure(error: sdk.TypeSafeError) -> JevUnavailableError | JevRequestError:
    if isinstance(error, sdk.TypeSafeAPIResponseValidationError):
        return JevUnusableError("the response did not match the expected shape")
    if isinstance(error, sdk.TypeSafeAPITimeoutError):
        return _RetryableError("the request timed out")
    if isinstance(error, sdk.TypeSafeAPIConnectionError):
        return _RetryableError("the connection failed")
    if isinstance(error, sdk.TypeSafeAPIError):
        message = f"Jev answered HTTP {error.status}"
        if error.status == 429 or error.status >= 500:
            return _RetryableError(message, parse_retry_after(error.headers.get("retry-after")))
        if error.status >= 400:
            return JevRequestError(message, error.status)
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
        secret = _Secret(api_key)
        api_key = ""
        _positive("timeout_seconds", timeout_seconds)
        _positive("deadline_seconds", deadline_seconds)
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be at least 1")
        if not 1 <= max_attempts <= MAX_ATTEMPTS:
            raise ValueError(f"max_attempts must be between 1 and {MAX_ATTEMPTS}")
        if not secret.usable():
            raise ValueError("the API key is not usable")
        transport = DeadlineTransport(deadline_seconds, max_concurrency)
        client: sdk.TypeSafeClient | None
        try:
            client = sdk.TypeSafeClient(
                api_key=secret.value,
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
            raise ValueError("the client could not be configured")
        self._sdk = client
        self._token = register_key(secret.value.strip())
        self._finalizer = weakref.finalize(self, unregister_later, self._token)
        self._max_attempts = max_attempts
        self._slots = threading.BoundedSemaphore(max_concurrency)
        self._sleep = sleep
        self._clock = clock
        self._lifecycle = threading.Condition()
        self._active = 0
        self._closed = False
        self._released = False

    def __repr__(self) -> str:
        return f"JevClient(model={JEV_MODEL!r})"

    def close(self) -> None:
        """Wait for asks in flight, then release the connection pool and stop masking the key."""
        with self._lifecycle:
            self._closed = True
            self._lifecycle.wait_for(lambda: self._active == 0)
            if self._released:
                return
            self._released = True
        self._finalizer.detach()
        self._sdk.close()
        unregister_key(self._token)

    def __enter__(self) -> "JevClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def ask(self, state: str, questions: Sequence[Question]) -> Advice:
        with self._lifecycle:
            if self._closed:
                raise JevUnavailableError("the client is closed")
            self._active += 1
        try:
            return self._ask(state, questions)
        finally:
            with self._lifecycle:
                self._active -= 1
                self._lifecycle.notify_all()

    def _ask(self, state: str, questions: Sequence[Question]) -> Advice:
        ids = [question.id for question in questions]
        if not state.strip():
            raise ValueError("state is empty")
        if not questions:
            raise ValueError("at least one question is required")
        if len(set(ids)) != len(ids):
            raise ValueError("question ids must be unique")
        wire = {question.id: to_wire(question) for question in questions}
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
            raise JevUnusableError("the response came from a different model version")
        usage = response.usage
        if usage.input_tokens is None or usage.output_tokens is None:
            raise JevUnusableError("the response did not report token usage")
        if set(response.answers) != {question.id for question in questions}:
            raise JevUnusableError("the answers do not match the questions")
        answers = [to_answer(question, response.answers[question.id]) for question in questions]
        if any(answer is None for answer in answers):
            raise JevUnusableError("an answer does not match its question")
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
            failure = JevUnusableError("the response reported impossible numbers")
        raise failure
