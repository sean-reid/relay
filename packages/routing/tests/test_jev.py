import logging
import socket
import threading
import traceback
from collections.abc import Callable, Iterator, Sequence

import pytest

from fake_jev import MODEL, FakeJev, Reply
from relay_routing.jev import (
    ChoiceAnswer,
    ChoiceQuestion,
    JevClient,
    JevRequestError,
    JevUnavailableError,
    NoulAnswer,
    NoulQuestion,
    Question,
    ScoreAnswer,
    ScoreQuestion,
)

KEY = "tsk-live-0123456789-SECRET"
STATE = "Add keyset pagination to the exporter."


def questions() -> list[Question]:
    return [
        ChoiceQuestion(
            id="type", instructions="Task type?", criteria={"feat": "new behavior", "fix": None}
        ),
        ScoreQuestion(id="reasoning", criteria=["low", "medium", "high"]),
        NoulQuestion(id="ambiguous", instructions="Is it ambiguous?"),
    ]


class Harness:
    def __init__(self, fake: FakeJev) -> None:
        self.fake = fake
        self.sleeps: list[float] = []
        self.ticks = iter(range(1000))

    def clock(self) -> float:
        return next(self.ticks) * 0.25

    def client(self, **options: float) -> JevClient:
        return JevClient(
            KEY,
            base_url=self.fake.url,
            sleep=self.sleeps.append,
            clock=self.clock,
            **options,  # type: ignore[arg-type]
        )


@pytest.fixture
def harness() -> Iterator[Harness]:
    fake = FakeJev()
    fake.start()
    yield Harness(fake)
    fake.stop()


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


def test_a_429_with_retry_after_waits_that_long_then_succeeds(harness: Harness) -> None:
    harness.fake.script(Reply(status=429, headers={"Retry-After": "2"}))
    advice = harness.client().ask(STATE, questions())
    assert advice.attempts == 2
    assert harness.sleeps == [2.0]
    assert len(harness.fake.requests) == 2


def test_retry_after_is_capped_at_thirty_seconds(harness: Harness) -> None:
    harness.fake.script(Reply(status=503, headers={"Retry-After": "600"}))
    harness.client().ask(STATE, questions())
    assert harness.sleeps == [30.0]


def test_a_429_that_keeps_failing_is_unavailable_after_the_allowed_attempts(
    harness: Harness,
) -> None:
    harness.fake.script(*[Reply(status=429, headers={"Retry-After": "1"})] * 5)
    with pytest.raises(JevUnavailableError):
        harness.client(max_attempts=3).ask(STATE, questions())
    assert len(harness.fake.requests) == 3
    assert harness.sleeps == [1.0, 1.0]


def test_a_server_error_backs_off_exponentially_with_jitter(harness: Harness) -> None:
    harness.fake.script(*[Reply(status=500)] * 5)
    with pytest.raises(JevUnavailableError):
        harness.client(max_attempts=3).ask(STATE, questions())
    assert len(harness.fake.requests) == 3
    first, second = harness.sleeps
    assert 0.25 <= first <= 0.5
    assert 0.5 <= second <= 1.0


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_a_refused_request_is_never_retried(harness: Harness, status: int) -> None:
    harness.fake.script(Reply(status=status))
    with pytest.raises(JevRequestError):
        harness.client().ask(STATE, questions())
    assert len(harness.fake.requests) == 1
    assert harness.sleeps == []


def test_a_stalled_response_times_out_and_is_retried(harness: Harness) -> None:
    harness.fake.script(*[Reply(stall_seconds=5)] * 2)
    with pytest.raises(JevUnavailableError, match="timed out"):
        harness.client(timeout_seconds=0.2, max_attempts=2).ask(STATE, questions())
    assert len(harness.fake.requests) == 2
    assert len(harness.sleeps) == 1


def test_a_connection_failure_is_retried_then_unavailable() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    sleeps: list[float] = []
    client = JevClient(KEY, base_url=f"http://127.0.0.1:{port}", sleep=sleeps.append)
    with pytest.raises(JevUnavailableError, match="connection"):
        client.ask(STATE, questions())
    assert len(sleeps) == 2


def test_a_different_model_version_is_unavailable_and_not_retried(harness: Harness) -> None:
    harness.fake.script(Reply(model="jev-latest"))
    with pytest.raises(JevUnavailableError, match="model version"):
        harness.client().ask(STATE, questions())
    assert len(harness.fake.requests) == 1


@pytest.mark.parametrize(
    "body",
    [b"not json at all", b"<html>gateway</html>", b"[]", b'{"model": "jev-1.14.0"}', b""],
)
def test_a_malformed_response_is_unavailable_and_not_retried(harness: Harness, body: bytes) -> None:
    harness.fake.script(Reply(body=body))
    with pytest.raises(JevUnavailableError):
        harness.client().ask(STATE, questions())
    assert len(harness.fake.requests) == 1
    assert harness.sleeps == []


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
    with pytest.raises(JevUnavailableError, match="kind"):
        harness.client().ask(STATE, questions())


def test_an_answer_for_an_unknown_id_is_unavailable(harness: Harness) -> None:
    extra = (
        b'{"model": "jev-1.14.0", "usage": {"input_tokens": 5, "output_tokens": 1},'
        b' "answers": {"a": {"type": "noul", "noul": 0.5}, "b": {"type": "noul", "noul": 0.5}}}'
    )
    harness.fake.script(Reply(body=extra))
    with pytest.raises(JevUnavailableError, match="do not match"):
        harness.client().ask(STATE, [NoulQuestion(id="a", instructions="x?")])


@pytest.mark.parametrize(
    ("state", "build"),
    [
        (STATE, list),
        (
            STATE,
            lambda: [
                NoulQuestion(id="a", instructions="x"),
                NoulQuestion(id="a", instructions="y"),
            ],
        ),
        ("", lambda: [NoulQuestion(id="a", instructions="x")]),
        ("  \n", lambda: [NoulQuestion(id="a", instructions="x")]),
    ],
)
def test_bad_input_raises_before_anything_is_sent(
    harness: Harness, state: str, build: Callable[[], Sequence[Question]]
) -> None:
    with pytest.raises(ValueError, match=r"empty|at least one|unique"):
        harness.client().ask(state, build())
    assert harness.fake.requests == []


def test_a_noul_question_needs_instructions_or_a_described_outcome() -> None:
    with pytest.raises(ValueError, match="instructions"):
        NoulQuestion(id="a")


@pytest.mark.parametrize("cap", [1, 2])
def test_no_more_than_max_concurrency_requests_are_in_flight(harness: Harness, cap: int) -> None:
    harness.fake.hold_seconds = 0.15
    client = harness.client(max_concurrency=cap)
    failures: list[BaseException] = []

    def work() -> None:
        try:
            client.ask(STATE, questions())
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=work) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    assert len(harness.fake.requests) == 6
    assert harness.fake.peak_in_flight == cap


@pytest.mark.parametrize(
    "bad", [{"max_attempts": 0}, {"max_concurrency": 0}, {"timeout_seconds": 0}]
)
def test_bad_options_are_refused(bad: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="positive"):
        JevClient(KEY, **bad)  # type: ignore[arg-type]


def test_an_unusable_key_is_refused_without_echoing_it() -> None:
    with pytest.raises(ValueError, match="not usable") as caught:
        JevClient("bad key\n")
    assert "bad key" not in str(caught.value)


def test_the_api_key_never_appears_in_errors_reprs_or_logs(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = harness.client(max_attempts=2, timeout_seconds=0.2)
    outcomes: list[BaseException] = []
    for reply in [
        Reply(status=400),
        Reply(status=500),
        Reply(status=429),
        Reply(model="other"),
        Reply(body=b"nope"),
        Reply(stall_seconds=3),
    ]:
        harness.fake.script(reply, reply)
        with pytest.raises((JevRequestError, JevUnavailableError)) as caught:
            client.ask(STATE, questions())
        outcomes.append(caught.value)
    seen = [str(error) + repr(error) for error in outcomes]
    seen += ["".join(traceback.format_exception(error)) for error in outcomes]
    seen += [repr(client), repr(vars(client)), caplog.text]
    assert harness.fake.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert not [text for text in seen if KEY in text or "SECRET" in text]
