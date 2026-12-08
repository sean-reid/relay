import gc
import logging
import threading
import time
import traceback
import weakref

import pytest
import typesafe_sdk as sdk

from fake_jev import Reply
from jev_harness import (
    KEY,
    STATE,
    Harness,
    make_harness,
    questions,
    run_with_timeout,
    wait_until,
)
from relay_routing import _http
from relay_routing.jev import (
    JevClient,
    JevRequestError,
    JevUnavailableError,
)

harness = pytest.fixture(make_harness)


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
    for kwargs in ({}, {"timeout_seconds": float("nan")}):
        with pytest.raises(ValueError, match=r"usable|timeout_seconds") as raised:
            JevClient("  bad SECRET key\n" if not kwargs else "good-SECRET-key", **kwargs)  # type: ignore[arg-type]
        assert raised.value.__context__ is None
        assert not [text for text in exposed_text(raised.value) if "SECRET" in text]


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


def test_keys_of_clients_built_on_other_threads_are_masked_while_another_client_logs(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    sdk_log = logging.getLogger("typesafe_sdk")
    problems: list[BaseException] = []

    def churn(number: int) -> None:
        try:
            for index in range(40):
                key = f"churn-{number}-{index}-SECRET"
                with JevClient(key, base_url=harness.fake.url):
                    sdk_log.debug("probe %s", key)
        except BaseException as error:
            problems.append(error)

    workers = [threading.Thread(target=churn, args=(n,)) for n in range(4)]
    for worker in workers:
        worker.start()
    client = harness.client()
    for _ in range(20):
        harness.fake.script(Reply(status=400))
        with pytest.raises(JevRequestError):
            client.ask(STATE, questions())
    for worker in workers:
        worker.join(timeout=20)
    assert problems == []
    probes = [r.getMessage() for r in caplog.records if r.getMessage().startswith("probe")]
    assert probes == [f"probe {_http.MASK}"] * 160
    assert "SECRET" not in caplog.text


def test_logging_while_the_registry_lock_is_held_does_not_deadlock(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    release = _http.register_key("held-SECRET")
    sdk_log = logging.getLogger("typesafe_sdk")

    class Dying:
        pass

    victim = Dying()
    weakref.finalize(victim, sdk_log.debug, "from a finalizer %s", "held-SECRET")
    _http._LOCK.acquire()
    try:

        def work() -> None:
            sdk_log.debug("same thread %s", "held-SECRET")

        run_with_timeout(work)

        def collect() -> None:
            nonlocal victim
            del victim
            gc.collect()

        run_with_timeout(collect)
    finally:
        _http._LOCK.release()
        _http.unregister_key(release)
    assert f"same thread {_http.MASK}" in caplog.text
    assert f"from a finalizer {_http.MASK}" in caplog.text
    assert "SECRET" not in caplog.text


def test_dropping_clients_and_collecting_while_the_registry_changes_does_not_hang(
    harness: Harness,
) -> None:
    gc.collect()
    before = _http.registered()
    stop = threading.Event()

    def updater() -> None:
        while not stop.is_set():
            _http.unregister_key(_http.register_key("updater-key"))

    thread = threading.Thread(target=updater, daemon=True)
    thread.start()

    def drop_clients() -> None:
        for _ in range(60):
            harness.client()
            gc.collect()

    # Collections then skip what earlier tests left, which alone can take them past the limit.
    gc.freeze()
    try:
        run_with_timeout(drop_clients, 20)
    finally:
        gc.unfreeze()
        stop.set()
        thread.join(5)
    gc.collect()
    assert _http.registered() == before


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


def test_an_sdk_construction_failure_is_not_reported_as_a_bad_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(**_: object) -> None:
        raise sdk.TypeSafeError("boom")

    monkeypatch.setattr(sdk, "TypeSafeClient", refuse)
    with pytest.raises(ValueError, match="could not be configured"):
        JevClient(KEY)


def test_an_unsupported_key_is_reported_as_a_bad_key() -> None:
    for key in ("", "   ", "has space", "naïve"):
        with pytest.raises(ValueError, match="not usable"):
            JevClient(key)


def test_close_waits_for_asks_in_flight_and_their_logs_stay_masked(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    harness.fake.hold_seconds = 0.5
    harness.fake.script(Reply(status=400))
    client = harness.client()
    outcome: list[BaseException] = []

    def work() -> None:
        try:
            client.ask(STATE, questions())
        except BaseException as error:
            outcome.append(error)

    thread = threading.Thread(target=work)
    thread.start()
    wait_until(lambda: len(harness.fake.requests) == 1)
    started = time.monotonic()
    client.close()
    waited = time.monotonic() - started
    thread.join(5)
    assert [type(error) for error in outcome] == [JevRequestError]
    assert waited > 0.2
    assert f"refused Bearer {_http.MASK}" in caplog.text
    assert "SECRET" not in caplog.text
