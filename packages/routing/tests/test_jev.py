import socket
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from fake_jev import Reply
from jev_harness import KEY, STATE, Harness, make_harness, questions, run_in_threads, wait_until
from relay_routing.jev import (
    MAX_ATTEMPTS,
    JevClient,
    JevRequestError,
    JevUnavailableError,
    JevUnusableError,
    NoulQuestion,
    Question,
)

harness = pytest.fixture(make_harness)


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
    ("bad", "message"),
    [
        ({"max_attempts": 0}, "max_attempts"),
        ({"max_concurrency": 0}, "max_concurrency"),
        ({"timeout_seconds": 0}, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds"),
        ({"timeout_seconds": float("inf")}, "timeout_seconds"),
        ({"deadline_seconds": float("nan")}, "deadline_seconds"),
        ({"deadline_seconds": float("inf")}, "deadline_seconds"),
        ({"deadline_seconds": -1}, "deadline_seconds"),
    ],
)
def test_bad_options_are_refused_with_their_own_message(
    bad: dict[str, float], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        JevClient(KEY, **bad)  # type: ignore[arg-type]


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
    wait_until(lambda: harness.fake.open_connections == 0)
    assert client.ask(STATE, questions()).attempts == 1
    assert harness.fake.accepted == 2


def test_sequential_asks_reuse_one_connection(harness: Harness) -> None:
    client = harness.client()
    client.ask(STATE, questions())
    client.ask(STATE, questions())
    assert harness.fake.accepted == 1


def test_an_idle_connection_outlives_the_http_library_default_keepalive(
    harness: Harness,
) -> None:
    client = harness.client()
    client.ask(STATE, questions())
    time.sleep(5.5)
    client.ask(STATE, questions())
    assert harness.fake.accepted == 1


def test_ask_after_close_is_unavailable_and_sends_nothing(harness: Harness) -> None:
    client = harness.client()
    client.close()
    with pytest.raises(JevUnavailableError, match="closed"):
        client.ask(STATE, questions())
    assert harness.fake.requests == []


@pytest.mark.parametrize("status", [401, 403, 422])
def test_a_refusal_carries_the_status_that_caused_it(harness: Harness, status: int) -> None:
    harness.fake.script(Reply(status=status))
    with pytest.raises(JevRequestError) as refused:
        harness.client().ask(STATE, questions())
    assert refused.value.status == status


def test_an_answer_that_breaks_the_contract_is_unusable_and_a_5xx_is_not(
    harness: Harness,
) -> None:
    harness.fake.script(Reply(model="jev-0.0.1"), Reply(status=500))
    with pytest.raises(JevUnusableError):
        harness.client(max_attempts=1).ask(STATE, questions())
    with pytest.raises(JevUnavailableError) as down:
        harness.client(max_attempts=1).ask(STATE, questions())
    assert not isinstance(down.value, JevUnusableError)
