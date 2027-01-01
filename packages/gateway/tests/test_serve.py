"""The launcher: start in process, serve through the fake provider, settle, revoke, stop."""

import asyncio
import logging
import os
import socket
import threading
from collections import deque
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import httpx
import litellm
import pytest
from litellm.proxy.auth import auth_utils, login_throttle

from relay_domain.catalog import load_catalog
from relay_domain.cost import settled_nanos
from relay_domain.usage import normalize
from relay_gateway.admission import AttemptBinding
from relay_gateway.fake_provider import COUNTED_TOKENS, RATE_LIMITS, USAGE, FakeUpstream
from relay_gateway.proxy_config import render_config
from relay_gateway.proxy_hooks import hooks, registered
from relay_gateway.serve import (
    AlreadyServingError,
    AttemptRevokedError,
    Limits,
    Serving,
    run_app,
    serving,
)
from relay_gateway.startup_log import (
    EXPECTED_FORMATTED,
    EXPECTED_PATTERN,
    PROXY_LOGGER,
    ExpectedStartup,
)

MODEL = "claude-sonnet-5-5"
USD = 10**9
HEADERS = {"anthropic-version": "2023-06-01"}
LIMITS = Limits(attempt=USD, task=USD, run=5 * USD, month=20 * USD)


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeUpstream, str]]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    fake = FakeUpstream()
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"


def _binding(name: str = "a1") -> AttemptBinding:
    return AttemptBinding(
        run_id="r1",
        task_id="t1",
        attempt_id=name,
        month="2026-11",
        model=MODEL,
        max_output_tokens=4_096,
    )


def _post(handle: Serving, token: str) -> httpx.Response:
    return httpx.post(
        f"{handle.base_url}/v1/messages",
        json={
            "model": MODEL,
            "max_tokens": 1024,
            "messages": [{"role": "user", "content": "hello"}],
        },
        headers=HEADERS | {"Authorization": f"Bearer {token}"},
        timeout=30,
    )


def test_a_request_settles_and_a_revoked_credential_is_refused(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    binding = _binding()
    with serving(api_base=api_base, count_tokens=_count) as handle:
        assert handle.base_url == f"http://127.0.0.1:{handle.port}"
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        response = _post(handle, token)
        assert response.status_code == 200, response.text
        assert handle.drain(binding)

        expected = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
        spent = handle.spent(binding)
        assert spent.model_dump() == {
            "nanos": expected,
            "held": 0,
            "requests": 1,
            "refused": 0,
            "unresolved": 0,
            "input_tokens": normalize(USAGE).prompt_tokens,
            "output_tokens": USAGE["output_tokens"],
            "tokens_per_minute": normalize(USAGE).prompt_tokens + USAGE["output_tokens"],
            "rate_limits": RATE_LIMITS,
            "rate_limit_waits": 0,
        }
        for scope, ceiling in zip(
            binding.scopes, (LIMITS.month, LIMITS.run, LIMITS.task, LIMITS.attempt), strict=True
        ):
            allowance = handle.ledger.allowance(scope)
            assert (allowance.limit, allowance.reserved, allowance.settled) == (
                ceiling,
                0,
                expected,
            )

        handle.revoke(binding)
        assert _post(handle, token).status_code == 401
        assert len(fake.sent()) == 1
        url = handle.base_url
    with pytest.raises(httpx.TransportError):
        httpx.get(url, timeout=2)


def test_a_second_launch_in_the_same_process_works(upstream: tuple[FakeUpstream, str]) -> None:
    _, api_base = upstream
    expected = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
    for name in ("first", "second"):
        binding = _binding(name)
        with serving(api_base=api_base, count_tokens=_count) as handle:
            token = handle.issue(binding, LIMITS, timedelta(minutes=5))
            assert _post(handle, token).status_code == 200
            assert handle.drain(binding)
            spent = handle.spent(binding)
            assert (spent.requests, spent.nanos) == (1, expected)


def test_the_attempt_limit_bounds_what_a_credential_can_spend(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    binding = _binding()
    with serving(api_base=api_base, count_tokens=_count) as handle:
        token = handle.issue(binding, LIMITS.model_copy(update={"attempt": 1_000}), timedelta(1))
        assert _post(handle, token).status_code == 402
    assert fake.sent() == []


def test_a_missing_provider_key_is_refused_up_front(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RELAY_PROVIDER_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="RELAY_PROVIDER_API_KEY"), serving():
        pass


def test_a_second_gateway_is_refused_while_one_is_serving(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        with pytest.raises(AlreadyServingError), serving(api_base=api_base, count_tokens=_count):
            pass
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        assert _post(handle, token).status_code == 200
    with serving(api_base=api_base, count_tokens=_count):
        pass


def test_a_request_is_refused_and_not_forwarded_when_the_hook_is_gone(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        litellm.logging_callback_manager.remove_callback_from_all_lists(hooks)
        response = _post(handle, token)
        assert response.status_code == 403, response.text
        assert "metering hook" in response.text
    assert fake.sent() == []


def test_the_environment_is_restored_on_exit(
    upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api_base = upstream
    monkeypatch.setenv("DATABASE_URL", "postgres://kept")
    monkeypatch.delenv("CONFIG_FILE_PATH", raising=False)
    with serving(api_base=api_base, count_tokens=_count):
        assert "DATABASE_URL" not in os.environ
        assert "CONFIG_FILE_PATH" in os.environ
    assert os.environ["DATABASE_URL"] == "postgres://kept"
    assert "CONFIG_FILE_PATH" not in os.environ


def test_issuing_for_a_revoked_attempt_is_an_error(upstream: tuple[FakeUpstream, str]) -> None:
    _, api_base = upstream
    binding = _binding()
    with serving(api_base=api_base, count_tokens=_count) as handle:
        handle.issue(binding, LIMITS, timedelta(minutes=5))
        handle.revoke(binding)
        with pytest.raises(AttemptRevokedError, match=binding.attempt_scope):
            handle.issue(binding, LIMITS, timedelta(minutes=5))


def test_startup_fails_when_the_hook_is_not_registered(
    upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api_base = upstream
    with monkeypatch.context() as patch:
        patch.setattr("relay_gateway.serve.registered", lambda: False)
        with (
            pytest.raises(RuntimeError, match="not installed after startup"),
            serving(api_base=api_base, count_tokens=_count),
        ):
            pass
    with serving(api_base=api_base, count_tokens=_count):
        pass


def test_startup_state_is_restored_after_a_normal_exit_and_a_failed_start(
    upstream: tuple[FakeUpstream, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, api_base = upstream
    logger = logging.getLogger(PROXY_LOGGER)
    filters = list(logger.filters)
    monkeypatch.setattr(litellm, "suppress_startup_output", False)
    with serving(api_base=api_base, count_tokens=_count):
        pass
    assert litellm.suppress_startup_output is False
    assert logger.filters == filters
    with monkeypatch.context() as patch:
        patch.setattr("relay_gateway.serve.registered", lambda: False)
        with (
            pytest.raises(RuntimeError, match="not installed after startup"),
            serving(api_base=api_base, count_tokens=_count),
        ):
            pass
    assert litellm.suppress_startup_output is False
    assert logger.filters == filters


def test_a_duplicate_registration_is_refused(upstream: tuple[FakeUpstream, str]) -> None:
    fake, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        assert registered()
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        litellm.callbacks.append(hooks)
        assert not registered()
        response = _post(handle, token)
        assert response.status_code == 403, response.text
    assert fake.sent() == []


@pytest.mark.parametrize("name", ["_async_success_callback", "_async_failure_callback"])
def test_a_hook_missing_from_a_settlement_list_is_refused(
    upstream: tuple[FakeUpstream, str], name: str
) -> None:
    fake, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        getattr(litellm, name).remove(hooks)
        assert not registered()
        assert _post(handle, token).status_code == 403
    assert fake.sent() == []


def test_token_counting_is_refused_when_the_hook_is_gone(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        token = handle.issue(_binding(), LIMITS, timedelta(minutes=5))
        litellm.logging_callback_manager.remove_callback_from_all_lists(hooks)
        response = httpx.post(
            f"{handle.base_url}/v1/messages/count_tokens",
            json={"model": MODEL, "messages": [{"role": "user", "content": "hello"}]},
            headers=HEADERS | {"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        assert response.status_code == 403, response.text
    assert fake.sent("/v1/messages/count_tokens") == []


def test_a_funds_refusal_outlives_the_bounded_audit_trail(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    binding = _binding()
    with serving(api_base=api_base, count_tokens=_count) as handle:
        handle.gateway.audit = deque(maxlen=3)
        token = handle.issue(binding, LIMITS.model_copy(update={"attempt": 1_000}), timedelta(1))
        assert _post(handle, token).status_code == 402
        for _ in range(8):
            response = httpx.post(
                f"{handle.base_url}/v1/messages",
                json={"model": "other", "max_tokens": 1, "messages": []},
                headers=HEADERS | {"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            assert response.status_code == 403
        assert [entry["reason"] for entry in handle.gateway.audit] == ["model"] * 3
        refusal = handle.funds_refusal(binding)
        assert refusal is not None
        assert (refusal.scope, refusal.limit) == (binding.attempt_scope, 1_000)
        assert handle.spent(binding).refused == 9


def test_a_refusal_met_through_funds_another_request_holds_is_not_short_on_settled_spend(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    binding = _binding("shared")
    with serving(api_base=api_base, count_tokens=_count) as handle:
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        handle.gateway.ledger.reserve("running-beside", (binding.scopes[0],), LIMITS.month - 1)
        assert _post(handle, token).status_code == 402
        refusal = handle.funds_refusal(binding)
        assert refusal is not None
        assert refusal.settled_short is False


def test_a_refusal_names_the_scope_settled_spend_leaves_short_past_one_that_is_only_held(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    binding = _binding("both")
    with serving(api_base=api_base, count_tokens=_count) as handle:
        _, run, task, _ = binding.scopes
        handle.seed(task, LIMITS.task - 1)
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        handle.gateway.ledger.reserve("running-beside", (run,), LIMITS.run - 1)
        assert _post(handle, token).status_code == 402
        refusal = handle.funds_refusal(binding)
        assert refusal is not None
        assert (refusal.scope, refusal.settled_short) == (task, True)


def test_funds_an_unknown_request_keeps_count_as_spent_for_a_refusal(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    binding = _binding("unknown")
    with serving(api_base=api_base, count_tokens=_count) as handle:
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        ledger = handle.gateway.ledger
        ledger.reserve("lost", (binding.scopes[0],), LIMITS.month - 1)
        ledger.mark_unknown("lost", "its usage never arrived")
        assert _post(handle, token).status_code == 402
        refusal = handle.funds_refusal(binding)
        assert refusal is not None
        assert refusal.settled_short is True


def test_a_hard_refusal_outranks_an_earlier_soft_one_of_the_same_attempt(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        gateway = handle.gateway
        for short in (False, True, False):
            gateway.record(
                "refused", "attempt-1", reason="funds", scope="month:x", settled_short=short
            )
        assert gateway.settled_short["attempt-1"] is True


def test_the_scope_of_a_refusal_goes_with_whether_it_was_settled_short(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    with serving(api_base=api_base, count_tokens=_count) as handle:
        gateway = handle.gateway
        for scope, short in (("run:x", False), ("task:x", True), ("month:x", False)):
            gateway.record("refused", "attempt-1", reason="funds", scope=scope, settled_short=short)
        assert gateway.funds_refusals["attempt-1"] == "task:x"
        assert gateway.settled_short["attempt-1"] is True


def test_a_refusal_the_settled_spend_explains_is_short_on_settled_spend(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    binding = _binding("spent")
    with serving(api_base=api_base, count_tokens=_count) as handle:
        handle.seed(binding.scopes[0], LIMITS.month - 1)
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        assert _post(handle, token).status_code == 402
        refusal = handle.funds_refusal(binding)
        assert refusal is not None
        assert refusal.settled_short is True


def test_seeded_spend_counts_against_the_limits_a_credential_is_issued_under(
    upstream: tuple[FakeUpstream, str],
) -> None:
    fake, api_base = upstream
    binding = _binding("seeded")
    each = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
    with serving(api_base=api_base, count_tokens=_count) as handle:
        handle.seed(binding.scopes[0], LIMITS.month - each // 2)
        token = handle.issue(binding, LIMITS, timedelta(minutes=5))
        assert _post(handle, token).status_code == 402
        assert handle.gateway.funds_refusals[binding.attempt_scope] == binding.scopes[0]
        assert fake.sent() == []
        assert handle.ledger.allowance(binding.scopes[0]).settled == LIMITS.month - each // 2


EXPECTED_LINES = (
    "LITELLM_MASTER_KEY is not set",
    "dangerously_permit_weak_or_unset_master_key is on",
    "gc.freeze pinned",
    "custom_auth_run_common_checks' is not set",
    "trusted_proxy_ranges is not set",
    "Proxy initialized with Config",
)


@pytest.fixture
def startup_warnings_unspent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_utils, "_custom_auth_common_checks_warning_emitted", False)
    login_throttle.warn_source_login_limit_is_off.cache_clear()


def _launch_and_log(api_base: str, other: str) -> None:
    with serving(api_base=api_base, count_tokens=_count):
        logging.getLogger(PROXY_LOGGER).warning(other)


def test_startup_is_quiet_and_other_proxy_warnings_still_print(
    upstream: tuple[FakeUpstream, str],
    capfd: pytest.CaptureFixture[str],
    startup_warnings_unspent: None,
) -> None:
    _, api_base = upstream
    logger = logging.getLogger(PROXY_LOGGER)
    filters = list(logger.filters)
    _launch_and_log(api_base, "a different warning during startup")
    captured = capfd.readouterr()
    output = captured.out + captured.err
    for line in EXPECTED_LINES:
        assert line not in output
    assert "a different warning during startup" in output
    assert logger.filters == filters


def test_the_filtered_lines_are_the_ones_the_pinned_litellm_emits(
    upstream: tuple[FakeUpstream, str],
    capfd: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    startup_warnings_unspent: None,
) -> None:
    _, api_base = upstream
    monkeypatch.setattr(ExpectedStartup, "filter", lambda self, record: True)
    _launch_and_log(api_base, "unrelated")
    captured = capfd.readouterr()
    output = captured.out + captured.err
    for text in EXPECTED_FORMATTED:
        assert text in output
    assert EXPECTED_PATTERN.search(output)


def test_the_rendered_config_declares_no_proxy_in_front() -> None:
    assert render_config(load_catalog())["general_settings"]["trusted_proxy_ranges"] == []


def test_the_handle_says_whether_the_server_is_still_running(
    upstream: tuple[FakeUpstream, str],
) -> None:
    _, api_base = upstream
    before = set(threading.enumerate())
    from litellm.proxy import proxy_server

    with serving(api_base=api_base, count_tokens=_count) as handle:
        (thread,) = [
            found
            for found in set(threading.enumerate()) - before
            if getattr(getattr(found, "_target", None), "__name__", "") == "run"
            and found._target.__self__.config.app is proxy_server.app  # type: ignore[attr-defined]
        ]
        assert handle.alive()
        thread._target.__self__.should_exit = True  # type: ignore[attr-defined]
        thread.join(timeout=10)
        assert not handle.alive()


def test_the_handle_is_dead_when_the_provider_relay_stops(
    upstream: tuple[FakeUpstream, str],
) -> None:
    from litellm.proxy import proxy_server

    _, api_base = upstream
    before = set(threading.enumerate())
    with serving(api_base=api_base, count_tokens=_count) as handle:
        (thread,) = [
            found
            for found in set(threading.enumerate()) - before
            if getattr(getattr(found, "_target", None), "__name__", "") == "run"
            and found._target.__self__.config.app is not proxy_server.app  # type: ignore[attr-defined]
        ]
        assert handle.alive()
        thread._target.__self__.should_exit = True  # type: ignore[attr-defined]
        thread.join(timeout=10)
        assert not handle.alive()


def _server_threads(before: set[threading.Thread]) -> list[threading.Thread]:
    return [
        found
        for found in set(threading.enumerate()) - before
        if getattr(getattr(found, "_target", None), "__name__", "") == "run"
    ]


def test_no_server_thread_outlives_the_gateway(upstream: tuple[FakeUpstream, str]) -> None:
    _, api_base = upstream
    before = set(threading.enumerate())
    with serving(api_base=api_base, count_tokens=_count):
        threads = _server_threads(before)
        assert len(threads) == 2
    assert [thread.is_alive() for thread in threads] == [False, False]


def test_a_request_that_never_ends_does_not_keep_its_server_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("relay_gateway.serve._GRACE_SECONDS", 0.2)
    arrived = threading.Event()

    async def never(scope: Any, receive: Any, send: Any) -> None:
        arrived.set()
        await asyncio.Event().wait()

    before = set(threading.enumerate())
    client = socket.socket()
    with client, run_app(never, lifespan="off") as port:
        (thread,) = _server_threads(before)
        client.connect(("127.0.0.1", port))
        client.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert arrived.wait(10)
    assert not thread.is_alive()


def test_a_server_too_slow_to_start_leaves_no_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("relay_gateway.serve._START_SECONDS", 0.1)

    async def slow(scope: Any, receive: Any, send: Any) -> None:
        await receive()
        await asyncio.sleep(0.5)
        await send({"type": "lifespan.startup.complete"})
        await receive()
        await send({"type": "lifespan.shutdown.complete"})

    before = set(threading.enumerate())
    with pytest.raises(RuntimeError, match="did not start"), run_app(slow, lifespan="on"):
        pass
    assert _server_threads(before) == []
