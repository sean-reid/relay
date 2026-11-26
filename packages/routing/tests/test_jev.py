import gc
import json
import logging
import socket
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from email.utils import format_datetime

import pytest

from fake_jev import MODEL, FakeJev, Reply
from relay_routing import _http
from relay_routing.jev import (
    MAX_ATTEMPTS,
    Advice,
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
    input_cost_nanos,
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


def run_in_threads(client: JevClient, count: int) -> list[BaseException]:
    failures: list[BaseException] = []

    def work() -> None:
        try:
            client.ask(STATE, questions())
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=work) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return failures


@pytest.mark.parametrize("cap", [1, 2])
def test_no_more_than_max_concurrency_requests_are_in_flight(harness: Harness, cap: int) -> None:
    harness.fake.hold_seconds = 0.1
    assert run_in_threads(harness.client(max_concurrency=cap), 6) == []
    assert len(harness.fake.requests) == 6
    assert harness.fake.peak_in_flight <= cap


def test_the_concurrency_cap_is_actually_reached(harness: Harness) -> None:
    harness.fake.hold_seconds = 0.3
    assert run_in_threads(harness.client(max_concurrency=2), 6) == []
    assert harness.fake.peak_in_flight == 2


@pytest.mark.parametrize(
    "bad", [{"max_attempts": 0}, {"max_concurrency": 0}, {"timeout_seconds": 0}]
)
def test_bad_options_are_refused(bad: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"positive|between"):
        JevClient(KEY, **bad)  # type: ignore[arg-type]


def test_an_unusable_key_is_refused_without_echoing_it() -> None:
    with pytest.raises(ValueError, match="not usable") as caught:
        JevClient("bad key\n")
    assert "bad key" not in str(caught.value)


def exposed_text(error: BaseException) -> list[str]:
    """Everything reachable from an error: messages, reprs, causes, contexts, frame locals."""
    texts: list[str] = []
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        texts += [str(current), repr(current), repr(current.args)]
        pending += [e for e in (current.__cause__, current.__context__) if e is not None]
        for frame, _ in traceback.walk_tb(current.__traceback__):
            texts += [repr(value) for value in frame.f_locals.values()]
    return texts


def trigger_every_failure(harness: Harness, client: JevClient) -> list[BaseException]:
    caught: list[BaseException] = []
    for reply in [
        Reply(status=400),
        Reply(status=500),
        Reply(status=429),
        Reply(model="other"),
        Reply(body=b"nope"),
        Reply(stall_seconds=3),
        Reply(input_tokens=-1),
    ]:
        harness.fake.script(reply, reply)
        with pytest.raises((JevRequestError, JevUnavailableError)) as raised:
            client.ask(STATE, questions())
        caught.append(raised.value)
    return caught


def test_errors_hold_no_key_and_no_chain_back_to_the_sdk(harness: Harness) -> None:
    client = harness.client(max_attempts=2, timeout_seconds=0.2)
    for error in trigger_every_failure(harness, client):
        assert error.__cause__ is None
        assert error.__context__ is None
        assert not [text for text in exposed_text(error) if "SECRET" in text]
    with pytest.raises(ValueError, match="not usable") as raised:
        JevClient("bad key\n")
    assert raised.value.__context__ is None


def test_the_key_is_masked_where_the_sdk_logs_a_response_body(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    client = harness.client(max_attempts=2, timeout_seconds=0.2)
    trigger_every_failure(harness, client)
    assert harness.fake.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert f"refused Bearer {_http.MASK}" in caplog.text
    assert "SECRET" not in caplog.text
    assert "SECRET" not in repr(client) + repr(vars(client))


def test_a_response_header_echoing_the_key_is_masked_in_every_logger(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    harness.fake.script(Reply(echo_header=True))
    harness.client().ask(STATE, questions())
    assert _http.MASK in caplog.text
    assert "SECRET" not in caplog.text


def test_a_padded_key_is_masked_as_it_is_sent(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    harness.fake.script(Reply(status=400))
    client = JevClient(f"  {KEY}\n", base_url=harness.fake.url)
    with pytest.raises(JevRequestError):
        client.ask(STATE, questions())
    assert harness.fake.requests[0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert f"refused Bearer {_http.MASK}" in caplog.text
    assert "SECRET" not in caplog.text


def test_escaped_spellings_of_a_key_are_masked(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    odd = 'tsk-"q"\\back\'s-SECRET'
    harness.fake.script(Reply(status=400))
    with JevClient(odd, base_url=harness.fake.url) as client, pytest.raises(JevRequestError):
        client.ask(STATE, questions())
    assert harness.fake.requests[0]["headers"]["Authorization"] == f"Bearer {odd}"
    assert "SECRET" not in caplog.text
    assert _http.MASK in caplog.text


def test_clients_built_on_other_threads_while_one_logs_do_not_break_it(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    stop = threading.Event()
    problems: list[BaseException] = []

    def churn(number: int) -> None:
        try:
            while not stop.is_set():
                JevClient(f"other-key-{number}-SECRET", base_url=harness.fake.url).close()
        except BaseException as error:
            problems.append(error)

    workers = [threading.Thread(target=churn, args=(n,)) for n in range(4)]
    for worker in workers:
        worker.start()
    try:
        client = harness.client()
        for _ in range(40):
            harness.fake.script(Reply(status=400))
            with pytest.raises(JevRequestError):
                client.ask(STATE, questions())
    finally:
        stop.set()
        for worker in workers:
            worker.join()
    assert problems == []
    assert "SECRET" not in caplog.text


def test_a_closed_or_collected_client_stops_masking_its_key(harness: Harness) -> None:
    gc.collect()
    before = _http.registered()
    closed = harness.client()
    dropped = harness.client()
    assert _http.registered() == before + 2
    closed.close()
    closed.close()
    assert _http.registered() == before + 1
    del dropped
    gc.collect()
    assert _http.registered() == before


def test_a_closed_client_releases_its_connection_pool(harness: Harness) -> None:
    with harness.client() as client:
        client.ask(STATE, questions())
    assert client._sdk._http_client.is_closed


@pytest.mark.parametrize("raw", ["3", " 3 ", "0003"])
def test_retry_after_accepts_whole_seconds(harness: Harness, raw: str) -> None:
    harness.fake.script(Reply(status=429, headers={"Retry-After": raw}))
    harness.client().ask(STATE, questions())
    assert harness.sleeps == [3.0]


def test_retry_after_accepts_an_http_date(harness: Harness) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(seconds=12), usegmt=True)
    harness.fake.script(Reply(status=503, headers={"Retry-After": when}))
    harness.client().ask(STATE, questions())
    (slept,) = harness.sleeps
    assert 9 <= slept <= 12


def test_a_far_future_http_date_is_capped(harness: Harness) -> None:
    when = format_datetime(datetime.now(UTC) + timedelta(days=2), usegmt=True)
    harness.fake.script(Reply(status=429, headers={"Retry-After": when}))
    harness.client().ask(STATE, questions())
    assert harness.sleeps == [30.0]


@pytest.mark.parametrize(
    "raw",
    ["-5", "inf", "nan", "1_0", "1e3", "3.5", "soon", "", "Wed, 21 Oct 2015 07:28:00 GMT"],
)
def test_unusable_retry_after_values_fall_back_to_backoff(harness: Harness, raw: str) -> None:
    harness.fake.script(Reply(status=429, headers={"Retry-After": raw}))
    harness.client().ask(STATE, questions())
    (slept,) = harness.sleeps
    assert 0.25 <= slept <= 0.5


def test_a_huge_retry_after_is_capped(harness: Harness) -> None:
    harness.fake.script(Reply(status=429, headers={"Retry-After": "9" * 400}))
    harness.client().ask(STATE, questions())
    assert harness.sleeps == [30.0]


def test_backoff_survives_absurd_attempt_numbers(harness: Harness) -> None:
    assert 0 < harness.client()._delay(5000, None) <= 30.0
    with pytest.raises(ValueError, match="between 1 and"):
        JevClient(KEY, max_attempts=MAX_ATTEMPTS + 1)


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


def test_a_response_that_drips_past_its_deadline_is_cut_off_and_frees_its_slot(
    harness: Harness,
) -> None:
    harness.fake.script(Reply(drip_seconds=0.02))
    client = harness.client(
        max_attempts=1, max_concurrency=1, timeout_seconds=2, deadline_seconds=0.4
    )
    started = time.monotonic()
    with pytest.raises(JevUnavailableError, match="timed out"):
        client.ask(STATE, questions())
    assert time.monotonic() - started < 1.5
    assert client.ask(STATE, questions()).attempts == 1
