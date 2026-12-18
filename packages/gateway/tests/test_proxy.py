"""The LiteLLM proxy with our auth and callbacks, against a local stand-in for the provider.

These exercise the real proxy code path. The upstream is simulated, so they show the wire
contract and the accounting, not real billing.
"""

import asyncio
import json
import os
import socket
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import litellm
import pytest
import yaml
from starlette.testclient import TestClient

from relay_domain.catalog import load_catalog
from relay_domain.cost import reservation_nanos, settled_nanos
from relay_domain.usage import normalize
from relay_gateway import provider_relay
from relay_gateway.admission import AttemptBinding
from relay_gateway.fake_provider import (
    COUNTED_TOKENS,
    RATE_LIMITS,
    TRICKLE_SECONDS,
    USAGE,
    FakeUpstream,
)
from relay_gateway.ledger import MemoryLedger, RequestState
from relay_gateway.proxy_config import render_config
from relay_gateway.proxy_hooks import hooks
from relay_gateway.runtime import Gateway, configure, current
from relay_gateway.serve import run_app

MODEL = "claude-sonnet-5-5"
HEADERS = {"anthropic-version": "2023-06-01", "anthropic-beta": "context-management-2025-06-27"}


class Harness:
    def __init__(self, client: TestClient, upstream: FakeUpstream) -> None:
        self.client = client
        self.upstream = upstream
        self.gateway: Gateway
        self.ledger: MemoryLedger
        self.count_failures = False
        self.upstream_url = ""
        self._serial = 0

    def reset(self) -> None:
        self.upstream.requests.clear()
        self.upstream.failing = None
        self.upstream.failing_headers = {}
        self.upstream.failures_left = None
        self.count_failures = False
        self.ledger = MemoryLedger({})

        async def count(body: Any, betas: tuple[str, ...]) -> int:
            if self.count_failures:
                raise RuntimeError("count unavailable")
            return int(COUNTED_TOKENS)

        self.gateway = Gateway(catalog=load_catalog(), ledger=self.ledger, count_tokens=count)
        configure(self.gateway)

    def attempt(
        self, *, model: str = MODEL, limit_usd: int = 5, ttl: int = 3600
    ) -> tuple[AttemptBinding, str]:
        self._serial += 1
        binding = AttemptBinding(
            run_id="r1",
            task_id="lean-proof",
            attempt_id=f"a{self._serial}",
            month="2026-11",
            model=model,
            max_output_tokens=16_000,
        )
        for scope in binding.scopes:
            self.ledger.set_limit(scope, limit_usd * 10**9)
        expires = datetime.now(UTC) + timedelta(seconds=ttl)
        return binding, self.gateway.credentials.issue(binding, expires, now=datetime.now(UTC))

    def post(self, token: str, text: str = "hello", **overrides: Any) -> Any:
        body = {
            "model": MODEL,
            "max_tokens": 1024,
            "system": [
                {"type": "text", "text": "Be terse.", "cache_control": {"type": "ephemeral"}}
            ],
            "messages": [{"role": "user", "content": text}],
        } | overrides
        return self.client.post(
            "/v1/messages?beta=true",
            json=body,
            headers=HEADERS | {"Authorization": f"Bearer {token}"},
        )

    def events(self, kind: str) -> list[dict[str, Any]]:
        deadline = time.time() + 5
        while time.time() < deadline:
            found = [entry for entry in self.gateway.audit if entry["event"] == kind]
            if found:
                return found
            time.sleep(0.02)
        return []


def _wait_until(condition: Callable[[], object], what: str, seconds: float) -> None:
    deadline = time.time() + seconds
    while not condition():
        assert time.time() < deadline, f"timed out after {seconds}s waiting for {what}"
        time.sleep(0.02)


@pytest.fixture(scope="module")
def started(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Harness]:
    upstream = FakeUpstream()
    with (
        run_app(upstream.app) as port,
        run_app(provider_relay.relay_app(f"http://127.0.0.1:{port}")) as relayed,
    ):
        config = render_config(load_catalog(), api_base=f"http://127.0.0.1:{relayed}")
        path: Path = tmp_path_factory.mktemp("proxy") / "config.yaml"
        path.write_text(yaml.safe_dump(config))
        os.environ.update(
            CONFIG_FILE_PATH=str(path),
            RELAY_PROVIDER_API_KEY="sk-ant-provider-secret-for-tests",
            LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY="true",
            LITELLM_TELEMETRY="False",
        )
        os.environ.pop("DATABASE_URL", None)
        from litellm.proxy import proxy_server

        harness = Harness(TestClient(proxy_server.app), upstream)
        harness.upstream_url = f"http://127.0.0.1:{port}"
        harness.reset()
        with harness.client:
            yield harness


@pytest.fixture(scope="module")
def proxy_url(started: Harness) -> Iterator[str]:
    from litellm.proxy import proxy_server

    with run_app(proxy_server.app, lifespan="off") as port:
        yield f"http://127.0.0.1:{port}"


@pytest.fixture
def proxy(started: Harness) -> Harness:
    started.reset()
    return started


class HealthCalls:
    def __init__(self, harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[tuple[str, str]] = []
        gateway = harness.gateway
        answered, fault = gateway.answered, gateway.fault

        def note_answered(attempt: str) -> None:
            self.calls.append(("answered", attempt))
            answered(attempt)

        def note_fault(attempt: str, kind: str) -> None:
            self.calls.append((kind, attempt))
            fault(attempt, kind)

        monkeypatch.setattr(gateway, "answered", note_answered)
        monkeypatch.setattr(gateway, "fault", note_fault)


@pytest.fixture
def health(proxy: Harness, monkeypatch: pytest.MonkeyPatch) -> HealthCalls:
    return HealthCalls(proxy, monkeypatch)


def test_a_request_is_reserved_forwarded_once_and_settled(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    response = proxy.post(token)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["content"][-1] == {"type": "text", "text": "ok"}
    assert body["usage"]["cache_creation_input_tokens"] == 4508

    (sent,) = proxy.upstream.sent()
    assert sent["headers"]["x-api-key"] == "sk-ant-provider-secret-for-tests"
    assert token not in json.dumps(sent)
    assert sent["headers"]["anthropic-version"] == "2023-06-01"
    assert "context-management-2025-06-27" in sent["headers"]["anthropic-beta"]
    assert sent["body"]["model"] == MODEL
    assert sent["body"]["max_tokens"] == 1024
    assert sent["body"]["system"][0]["cache_control"] == {"type": "ephemeral"}

    price = load_catalog().price(MODEL)
    (admitted,) = proxy.events("admitted")
    assert admitted["reserved"] == reservation_nanos(COUNTED_TOKENS, 1024, price)
    assert admitted["counted_by"] == "provider"
    (settled,) = proxy.events("settled")
    assert settled["settled"] == settled_nanos(normalize(USAGE), price)
    assert settled["provider_request_id"].startswith("req_fake")
    assert settled["model_matches"] is True
    for scope in binding.scopes:
        allowance = proxy.ledger.allowance(scope)
        assert (allowance.reserved, allowance.settled) == (0, settled["settled"])


def _sse(text: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]


def test_streaming_tool_use_passes_through_and_settles_once(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    response = proxy.post(token, "scenario:tool", stream=True)
    assert response.status_code == 200, response.text
    events = _sse(response.text)
    kinds = [event["type"] for event in events]
    assert kinds[0] == "message_start"
    assert kinds[-2:] == ["message_delta", "message_stop"]

    blocks = [event["content_block"] for event in events if event["type"] == "content_block_start"]
    assert [block["type"] for block in blocks] == ["thinking", "text", "tool_use"]
    assert blocks[2]["name"] == "Read"
    partial = "".join(
        event["delta"]["partial_json"]
        for event in events
        if event["type"] == "content_block_delta" and event["delta"]["type"] == "input_json_delta"
    )
    assert json.loads(partial) == {"file_path": "/work/src/lib.rs"}
    signatures = [
        event["delta"]["signature"]
        for event in events
        if event["type"] == "content_block_delta" and event["delta"]["type"] == "signature_delta"
    ]
    assert signatures == ["c2lnbmF0dXJl"]

    assert len(proxy.upstream.sent()) == 1
    (settled,) = proxy.events("settled")
    assert settled["settled"] == settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == 0


@pytest.mark.parametrize("stream", [False, True])
def test_the_providers_rate_limit_headers_are_kept_for_the_attempt_and_nothing_else(
    proxy: Harness, stream: bool
) -> None:
    binding, token = proxy.attempt()
    response = proxy.post(token, stream=stream)
    assert response.status_code == 200, response.text
    proxy.events("settled")
    kept = proxy.gateway.rate_limits[binding.attempt_scope]
    assert kept == RATE_LIMITS
    assert all(name.startswith("anthropic-ratelimit-") for name in kept)
    spent = json.dumps(kept)
    assert "request-id" not in spent
    assert "req_fake" not in spent
    assert proxy.gateway.rate_limits.keys() == {binding.attempt_scope}


def test_the_tokens_a_request_settled_are_counted_per_minute(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    assert proxy.post(token).status_code == 200
    (settled,) = proxy.events("settled")
    tokens = settled["input_tokens"] + settled["output_tokens"]
    assert tokens > 0
    assert proxy.gateway.peak_tokens_per_minute(binding.attempt_scope) == tokens


def test_token_counting_is_served_and_reserves_nothing(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    response = proxy.client.post(
        "/v1/messages/count_tokens?beta=true",
        json={"model": MODEL, "messages": [{"role": "user", "content": "hello"}]},
        headers=HEADERS | {"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["input_tokens"] == COUNTED_TOKENS
    assert len(proxy.upstream.sent("/v1/messages/count_tokens")) == 1
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == 0


@pytest.mark.parametrize(
    ("overrides", "status", "reason"),
    [
        ({"model": "claude-fable-5-2"}, 403, "model"),
        ({"max_tokens": 16_001}, 400, "output_ceiling"),
        ({"fallbacks": [{"model": "claude-haiku-5-5"}]}, 400, "field"),
        ({"num_retries": 3}, 400, "field"),
        ({"timeout": 0.01}, 400, "field"),
        ({"service_tier": "auto"}, 400, "field"),
        ({"mcp_servers": []}, 400, "field"),
        ({"metadata": {"user_id": "u", "tags": ["x"]}}, 400, "field"),
        ({"tools": [{"type": 7, "name": "x"}]}, 400, "server_tool"),
        ({"api_key": "sk-other"}, 400, "field"),
        ({"headers": {"x-evil": "1"}}, 400, "field"),
        ({"extra_headers": {"x-evil": "1"}}, 400, "field"),
        ({"provider_specific_header": {"extra_headers": {"x-evil": "1"}}}, 400, "field"),
        ({"litellm_metadata": {"tags": ["x"]}}, 400, "field"),
        ({"speed": "fast"}, 400, "field"),
        ({"tools": [{"type": "web_search_20260209", "name": "web_search"}]}, 400, "server_tool"),
        (
            {
                "system": [
                    {
                        "type": "text",
                        "text": "x",
                        "cache_control": {"type": "ephemeral", "ttl": "1h"},
                    }
                ]
            },
            400,
            "cache_ttl",
        ),
    ],
)
def test_requests_outside_policy_never_reach_the_provider(
    proxy: Harness, overrides: dict[str, Any], status: int, reason: str
) -> None:
    binding, token = proxy.attempt()
    response = proxy.post(token, **overrides)
    assert response.status_code == status, response.text
    assert response.json()["type"] == "error"
    assert proxy.upstream.sent() == []
    assert proxy.events("refused")[0]["reason"] == reason
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == 0


def test_client_tools_are_allowed(proxy: Harness) -> None:
    _, token = proxy.attempt()
    tools = [
        {"name": "Read", "description": "Read a file", "input_schema": {"type": "object"}},
        {"type": "bash_20250124", "name": "bash"},
    ]
    assert proxy.post(token, tools=tools).status_code == 200


def test_a_request_the_budget_cannot_cover_is_refused_before_it_is_sent(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.ledger.set_limit(binding.attempt_scope, 1_000)
    response = proxy.post(token)
    assert response.status_code == 402, response.text
    assert proxy.upstream.sent() == []
    refused = proxy.events("refused")[0]
    assert (refused["reason"], refused["scope"]) == ("funds", binding.attempt_scope)


@pytest.mark.parametrize("credential", ["", "relay-not-issued", "sk-ant-provider-secret-for-tests"])
def test_only_an_issued_attempt_credential_is_accepted(proxy: Harness, credential: str) -> None:
    response = proxy.post(credential)
    assert response.status_code == 401, response.text
    assert proxy.upstream.requests == []


MISSING_CREDENTIALS: list[tuple[str, dict[str, str]]] = [
    ("no credential header", {}),
    ("empty authorization", {"Authorization": ""}),
    ("bearer with nothing after it", {"Authorization": "Bearer "}),
    ("bearer with only spaces", {"Authorization": "Bearer    "}),
    ("empty x-api-key", {"x-api-key": ""}),
    ("blank x-api-key", {"x-api-key": "   "}),
]


@pytest.mark.parametrize(
    "headers", [h for _, h in MISSING_CREDENTIALS], ids=[n for n, _ in MISSING_CREDENTIALS]
)
def test_a_request_without_a_credential_gets_the_envelope_a_forged_token_gets(
    proxy: Harness, headers: dict[str, str]
) -> None:
    binding, _ = proxy.attempt()
    forged = proxy.post("relay-not-issued")
    response = proxy.client.post(
        "/v1/messages?beta=true",
        json={"model": MODEL, "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]},
        headers=HEADERS | headers,
    )
    assert response.status_code == 401, response.text
    assert response.json() == forged.json()
    for name in ("www-authenticate", "content-type"):
        assert response.headers.get(name) == forged.headers.get(name)
    assert proxy.upstream.requests == []
    assert proxy.ledger.in_flight(binding.attempt_scope) == ()
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == 0
    assert [entry for entry in proxy.gateway.audit if entry["event"] == "admitted"] == []


def test_an_expired_or_revoked_credential_stops_working(proxy: Harness) -> None:
    _, expired = proxy.attempt(ttl=-1)
    assert proxy.post(expired).status_code == 401
    binding, token = proxy.attempt()
    assert proxy.post(token).status_code == 200
    proxy.gateway.revoke(binding.attempt_scope)
    assert proxy.post(token).status_code == 401
    assert len(proxy.upstream.sent()) == 1


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/chat/completions"),
        ("POST", "/chat/completions"),
        ("POST", "/v1/embeddings"),
        ("GET", "/v1/models"),
        ("GET", "/model/info"),
        ("POST", "/key/generate"),
        ("POST", "/model/new"),
        ("GET", "/config/yaml"),
    ],
)
def test_an_attempt_credential_reaches_nothing_but_messages(
    proxy: Harness, method: str, path: str
) -> None:
    _, token = proxy.attempt()
    response = proxy.client.request(
        method,
        path,
        json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}], "input": "hi"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code in (401, 403, 404, 405), (response.status_code, response.text[:200])
    assert proxy.upstream.requests == []


def test_a_failed_count_falls_back_to_a_bound_that_needs_no_provider(proxy: Harness) -> None:
    _, token = proxy.attempt()
    proxy.count_failures = True
    assert proxy.post(token, "x" * 5_000).status_code == 200
    (admitted,) = proxy.events("admitted")
    assert admitted["counted_by"].startswith("bytes")
    assert admitted["prompt_tokens"] > 5_000


def test_a_different_answering_model_is_recorded(proxy: Harness) -> None:
    _, token = proxy.attempt()
    assert proxy.post(token, "scenario:other_model").status_code == 200
    (settled,) = proxy.events("settled")
    assert (settled["response_model"], settled["model_matches"]) == ("claude-haiku-5-5", False)


@pytest.mark.parametrize(("scenario", "status"), [("overloaded", 529), ("invalid", 400)])
def test_a_provider_error_is_sent_once_and_settles_at_zero(
    proxy: Harness, scenario: str, status: int
) -> None:
    binding, token = proxy.attempt()
    response = proxy.post(token, f"scenario:{scenario}")
    assert response.status_code == status, response.text
    assert len(proxy.upstream.sent()) == 1
    (settled,) = proxy.events("settled")
    assert settled["settled"] == 0
    assert settled["provider_error"].endswith("_error")
    assert proxy.ledger.allowance(binding.attempt_scope).available == 5 * 10**9


@pytest.mark.parametrize(
    ("failing", "fault"),
    [
        ((500, "api_error"), "away"),
        ((529, "overloaded_error"), "away"),
        ((400, "invalid_request_error"), None),
        ((401, "authentication_error"), "refused"),
        ((403, "permission_error"), None),
    ],
)
def test_the_gateway_records_when_the_provider_refused_the_key_or_was_away(
    proxy: Harness, failing: tuple[int, str], fault: str | None
) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = failing
    assert proxy.post(token).status_code == failing[0]
    proxy.events("settled")
    assert proxy.gateway.provider_faults.get(binding.attempt_scope) == fault
    if fault == "refused":
        time.sleep(5.5)  # the router keeps the deployment out for five seconds after a 401


def test_a_403_for_a_model_is_kept_with_the_model_and_the_providers_words_and_is_no_fault(
    proxy: Harness,
) -> None:
    said = "Your API key does not have permission to use the specified resource."
    binding, token = proxy.attempt()
    proxy.upstream.denied = {MODEL: said}
    try:
        assert proxy.post(token).status_code == 403
        proxy.events("settled")
    finally:
        proxy.upstream.denied = {}
    scope = binding.attempt_scope
    assert proxy.gateway.provider_faults.get(scope) is None
    assert proxy.gateway.last_outcomes[scope] == "denied"
    assert proxy.gateway.denials[scope] == f"the provider denied the key access to {MODEL}: {said}"


CAP = (
    429,
    "rate_limit_error",
    "You have reached your API usage limits: access resumes on the first of the month.",
    {"error_code": "enforced_spend_limit_reached"},
)
OWNER_LIMIT = (
    400,
    "invalid_request_error",
    "You have reached your specified workspace API usage limits. You will regain access soon.",
)


@pytest.mark.parametrize(
    ("failing", "outcome", "kind"),
    [
        (CAP, "limited", "spend_cap"),
        (OWNER_LIMIT, "limited", "spend_limit"),
        (
            (400, "invalid_request_error", "prompt is too long: 250000 tokens > 200000 maximum"),
            "answered",
            None,
        ),
    ],
)
def test_a_spend_limit_is_told_from_a_rate_limit_and_from_a_bad_request(
    proxy: Harness, failing: tuple[Any, ...], outcome: str, kind: str | None
) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = failing
    try:
        assert proxy.post(token).status_code == failing[0]
        proxy.events("settled")
    finally:
        proxy.upstream.failing = None
    scope = binding.attempt_scope
    assert proxy.gateway.last_outcomes[scope] == outcome
    assert (proxy.gateway.limits[scope][0] if kind else None) == kind
    if kind:
        assert proxy.gateway.limits[scope][1] == failing[2]


@pytest.mark.parametrize(
    "raw",
    [
        (403, "text/html", "<html><body>403 Forbidden</body></html>"),
        (403, "application/json", '{"error": "blocked in your region"}'),
        (403, "application/json", '{"type":"error","error":{"type":"api_error","message":"no"}}'),
    ],
)
def test_a_403_that_is_not_the_providers_permission_error_stays_a_refused_key(
    proxy: Harness, raw: tuple[int, str, str]
) -> None:
    binding, token = proxy.attempt()
    scope = binding.attempt_scope
    proxy.upstream.raw = raw
    try:
        proxy.post(token)
        deadline = time.time() + 5
        while scope not in proxy.gateway.last_outcomes and time.time() < deadline:
            time.sleep(0.05)
    finally:
        proxy.upstream.raw = None
    assert proxy.gateway.last_outcomes[scope] == "refused"
    assert proxy.gateway.provider_faults[scope] == "refused"
    assert scope not in proxy.gateway.denials
    time.sleep(5.5)  # the router keeps the deployment out for five seconds after a 401


def test_a_connection_failure_is_away_and_a_refused_key_outranks_it() -> None:
    import litellm

    from relay_gateway.proxy_hooks import _provider_fault

    refused = litellm.exceptions.APIConnectionError(
        message="refused", llm_provider="anthropic", model=MODEL
    )
    assert _provider_fault(refused) == "away"
    assert _provider_fault(litellm.exceptions.Timeout("slow", MODEL, "anthropic")) == "away"
    assert _provider_fault(RuntimeError("boom")) is None
    assert (
        _provider_fault(
            litellm.exceptions.PermissionDeniedError(
                "no",
                "anthropic",
                MODEL,
                httpx.Response(403, request=httpx.Request("POST", "http://x")),
            )
        )
        == "refused"
    )
    gateway = Gateway(catalog=load_catalog(), ledger=MemoryLedger({}), count_tokens=None)  # type: ignore[arg-type]
    gateway.fault("a", "away")
    gateway.fault("a", "refused")
    gateway.fault("a", "away")
    assert gateway.provider_faults == {"a": "refused"}


def test_a_stream_that_ends_without_final_usage_keeps_its_reservation(
    proxy: Harness, health: HealthCalls
) -> None:
    binding, token = proxy.attempt()
    proxy.post(token, "scenario:truncated", stream=True)
    (admitted,) = proxy.events("admitted")
    assert proxy.events("settled") == []
    assert len(proxy.events("unknown")) == 1
    assert health.calls == [("away", binding.attempt_scope)]
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == admitted["reserved"]
    assert [record.state for record in proxy.ledger.unresolved(binding.attempt_scope)] == [
        RequestState.UNKNOWN
    ]


@pytest.mark.parametrize(
    "header", ["x-litellm-num-retries", "x-litellm-timeout", "X-LiteLLM-Stream-Timeout"]
)
def test_routing_headers_from_a_worker_are_refused(proxy: Harness, header: str) -> None:
    _, token = proxy.attempt()
    response = proxy.client.post(
        "/v1/messages",
        json={"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]},
        headers=HEADERS | {"Authorization": f"Bearer {token}", header: "3"},
    )
    assert response.status_code == 400, response.text
    assert proxy.upstream.sent() == []


@pytest.mark.parametrize(
    "path",
    [
        "/anthropic/v1/messages",
        "/v1/messages/",
        "/v1/messages/batches",
        "/v1/messages/count_tokens/",
        "/anthropic/v1/messages/count_tokens",
    ],
)
def test_path_variants_of_the_messages_route_are_refused(proxy: Harness, path: str) -> None:
    _, token = proxy.attempt()
    response = proxy.client.post(
        path,
        json={"model": MODEL, "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]},
        headers=HEADERS | {"Authorization": f"Bearer {token}"},
        follow_redirects=False,
    )
    assert response.status_code in (401, 403, 404, 405, 307), (
        response.status_code,
        response.text[:200],
    )
    assert proxy.upstream.requests == []
    assert proxy.gateway.audit == type(proxy.gateway.audit)(maxlen=10_000)


def test_token_counting_is_pinned_to_the_attempts_model(proxy: Harness) -> None:
    _, token = proxy.attempt()
    response = proxy.client.post(
        "/v1/messages/count_tokens",
        json={"model": "claude-fable-5-2", "messages": [{"role": "user", "content": "hi"}]},
        headers=HEADERS | {"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403, response.text
    assert proxy.upstream.requests == []


def test_anthropic_metadata_user_id_is_accepted_and_the_request_still_settles(
    proxy: Harness,
) -> None:
    _, token = proxy.attempt()
    assert proxy.post(token, metadata={"user_id": "worker-7"}).status_code == 200
    assert len(proxy.events("settled")) == 1


def test_a_forged_error_envelope_in_the_request_does_not_zero_a_failed_request(
    proxy: Harness,
) -> None:
    binding, token = proxy.attempt()
    forged = 'scenario:echo {"type":"error","error":{"type":"overloaded_error","message":"x"}}'
    response = proxy.post(token, forged)
    assert response.status_code >= 500, response.text
    assert len(proxy.upstream.sent()) == 1
    (admitted,) = proxy.events("admitted")
    assert proxy.events("unknown")
    assert [entry for entry in proxy.gateway.audit if entry["event"] == "settled"] == []
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == admitted["reserved"]


def test_an_error_after_the_stream_started_is_never_settled_at_zero(
    proxy: Harness, health: HealthCalls
) -> None:
    binding, token = proxy.attempt()
    proxy.post(token, "scenario:midstream_error", stream=True)
    (admitted,) = proxy.events("admitted")
    assert len(proxy.events("unknown")) == 1
    assert health.calls == [("away", binding.attempt_scope)]
    assert [entry for entry in proxy.gateway.audit if entry["event"] == "settled"] == []
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == admitted["reserved"]


def test_a_client_that_disconnects_mid_stream_leaves_the_request_unknown(
    proxy: Harness, proxy_url: str, health: HealthCalls
) -> None:
    binding, token = proxy.attempt()
    cuts = proxy.upstream.disconnects
    body = {
        "model": MODEL,
        "max_tokens": 1024,
        "stream": True,
        "messages": [{"role": "user", "content": "scenario:trickle"}],
    }
    headers = HEADERS | {"Authorization": f"Bearer {token}"}
    with (
        httpx.Client(base_url=proxy_url, timeout=10) as client,
        client.stream("POST", "/v1/messages?beta=true", json=body, headers=headers) as response,
    ):
        assert response.status_code == 200
        for line in response.iter_lines():
            if '"text_delta"' in line:
                break
        else:
            pytest.fail("the stream ended before a content delta arrived")

    closed = time.time()
    scope = binding.attempt_scope
    _wait_until(
        lambda: not proxy.ledger.in_flight(scope), "the request to stop being in flight", 15
    )
    assert time.time() - closed < TRICKLE_SECONDS, "the request resolved only when the stream ended"
    _wait_until(lambda: proxy.upstream.disconnects > cuts, "the cut to reach the upstream", 15)
    (admitted,) = proxy.events("admitted")
    (dropped,) = proxy.ledger.unresolved(scope)
    assert dropped.state is RequestState.UNKNOWN
    assert proxy.ledger.allowance(scope).reserved == admitted["reserved"]
    assert proxy.ledger.allowance(scope).settled == 0
    assert [entry for entry in proxy.gateway.audit if entry["event"] == "settled"] == []
    (unknown,) = proxy.events("unknown")
    assert unknown["reason"] == "client disconnected before the final usage"
    assert health.calls == []

    follow_up = proxy.post(token, "hello")
    assert follow_up.status_code == 200, follow_up.text
    (settled,) = proxy.events("settled")
    cost = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
    assert settled["settled"] == cost
    assert [record.state for record in proxy.ledger.unresolved(scope)] == [RequestState.UNKNOWN]
    assert proxy.ledger.allowance(scope).reserved == admitted["reserved"]
    assert proxy.ledger.allowance(scope).settled == cost


def _audit_of(proxy: Harness, *kinds: str) -> list[dict[str, Any]]:
    return [entry for entry in proxy.gateway.audit if entry["event"] in kinds]


def _delay_success_callback(monkeypatch: pytest.MonkeyPatch, seconds: float) -> list[str]:
    """Hold every success callback back; the returned list gains an entry as each one finishes."""
    original = hooks.async_log_success_event
    finished: list[str] = []

    async def delayed(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(seconds)
        await original(*args, **kwargs)
        finished.append("done")

    monkeypatch.setattr(hooks, "async_log_success_event", delayed)
    return finished


def _read_reply(client: httpx.Client, token: str, **overrides: Any) -> httpx.Response:
    body = {
        "model": MODEL,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "hello"}],
    } | overrides
    headers = HEADERS | {"Authorization": f"Bearer {token}"}
    with client.stream("POST", "/v1/messages?beta=true", json=body, headers=headers) as response:
        response.read()
        return response


def test_the_next_request_is_never_refused_after_a_stream_is_read(
    proxy: Harness, proxy_url: str, monkeypatch: pytest.MonkeyPatch, health: HealthCalls
) -> None:
    callbacks = _delay_success_callback(monkeypatch, 0.5)
    binding, token = proxy.attempt()
    rounds = 8
    with httpx.Client(base_url=proxy_url, timeout=20) as client:
        statuses = [_read_reply(client, token, stream=True).status_code for _ in range(rounds)]
    assert statuses == [200] * rounds
    _wait_until(lambda: len(callbacks) == rounds, "every success callback", 15)
    assert _audit_of(proxy, "unknown", "refused") == []
    cost = settled_nanos(normalize(USAGE), load_catalog().price(MODEL))
    allowance = proxy.ledger.allowance(binding.attempt_scope)
    assert (allowance.reserved, allowance.settled) == (0, rounds * cost)
    assert not proxy.ledger.unresolved(binding.attempt_scope)
    ids = [entry["provider_request_id"] for entry in _audit_of(proxy, "settled")]
    assert len(ids) == len(set(ids)) == rounds
    assert all(found.startswith("req_fake") for found in ids)
    assert [kind for kind, _ in health.calls] == ["answered"] * rounds


def test_a_second_request_waits_for_the_first_to_resolve(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.ledger.reserve("held", binding.scopes, 1, exclusive_scope=binding.attempt_scope)
    response = proxy.post(token)
    assert response.status_code == 429, response.text
    assert proxy.upstream.sent() == []


def test_images_need_the_providers_count(proxy: Harness) -> None:
    _, token = proxy.attempt()
    proxy.count_failures = True
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
    }
    response = proxy.post(token, messages=[{"role": "user", "content": [image]}])
    assert response.status_code == 400, response.text
    assert proxy.events("refused")[0]["reason"] == "uncounted"
    assert proxy.upstream.sent() == []


@pytest.mark.parametrize("field", ["api_base", "base_url"])
def test_a_worker_cannot_redirect_the_upstream(proxy: Harness, field: str) -> None:
    _, token = proxy.attempt()
    try:
        status = proxy.post(token, **{field: "http://127.0.0.1:1"}).status_code
    except Exception:
        status = 500
    assert status >= 400
    assert proxy.upstream.sent() == []
    assert [entry for entry in proxy.gateway.audit if entry["event"] == "admitted"] == []


BALANCE = (
    "Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing."
)


def _last_outcome(proxy: Harness, binding: AttemptBinding) -> str | None:
    proxy.events("settled") or proxy.events("unknown")
    return proxy.gateway.last_outcomes.get(binding.attempt_scope)


def test_a_request_that_finishes_is_the_providers_answer(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    assert proxy.post(token).status_code == 200
    assert _last_outcome(proxy, binding) == "answered"


@pytest.mark.parametrize(
    ("failing", "outcome"),
    [
        ((500, "api_error"), "away"),
        ((529, "overloaded_error"), "away"),
        ((401, "authentication_error"), "refused"),
        ((400, "invalid_request_error", BALANCE), "billing"),
        ((400, "invalid_request_error", "max_tokens: too large"), "answered"),
        ((402, "billing_error", BALANCE), "answered"),
        ((400, "api_error", BALANCE), "answered"),
    ],
)
def test_the_gateway_keeps_the_kind_of_the_providers_last_error(
    proxy: Harness, failing: tuple[int, ...], outcome: str
) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = failing
    assert proxy.post(token).status_code == failing[0]
    assert _last_outcome(proxy, binding) == outcome
    if outcome == "refused":
        time.sleep(5.5)  # the router keeps the deployment out for five seconds after a 401


def test_an_answer_after_a_fault_is_the_last_outcome(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = (500, "api_error")
    proxy.post(token)
    proxy.events("settled")
    proxy.upstream.failing = None
    assert proxy.post(token).status_code == 200
    _wait_until(
        lambda: proxy.gateway.last_outcomes.get(binding.attempt_scope) == "answered",
        "the answer",
        5,
    )
    assert proxy.gateway.provider_faults[binding.attempt_scope] == "away"


def test_a_balance_message_in_the_request_is_not_the_providers_answer(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = (400, "invalid_request_error", "max_tokens: too large")
    proxy.post(token, f"Your {BALANCE}")
    assert _last_outcome(proxy, binding) == "answered"


def test_a_refusal_before_admission_records_no_outcome(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.ledger.set_limit(binding.attempt_scope, 1_000)
    assert proxy.post(token).status_code == 402
    proxy.events("refused")
    assert proxy.gateway.last_outcomes == {}
    proxy.ledger.reserve("held", binding.scopes, 1, exclusive_scope=binding.attempt_scope)
    assert proxy.post(token).status_code == 429
    assert proxy.gateway.last_outcomes == {}
    assert proxy.upstream.sent() == []


def test_a_stream_cut_before_its_final_usage_is_the_provider_not_serving(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.post(token, "scenario:truncated", stream=True)
    assert _last_outcome(proxy, binding) == "away"
    assert proxy.gateway.provider_faults[binding.attempt_scope] == "away"


def test_an_error_event_in_the_stream_is_the_provider_not_serving(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.post(token, "scenario:midstream_error", stream=True)
    assert _last_outcome(proxy, binding) == "away"


def test_a_stream_that_finishes_is_the_providers_answer(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.post(token, "scenario:tool", stream=True)
    assert _last_outcome(proxy, binding) == "answered"


class Stream:
    """A provider stream cut into chunks, with the logging object LiteLLM keeps its headers on."""

    def __init__(self, chunks: list[bytes], request_id: str | None = "req_unit") -> None:
        self._chunks = chunks
        headers = {"request-id": request_id} if request_id else {}
        self.logging = SimpleNamespace(model_call_details={"response_headers": headers})

    async def __aiter__(self) -> Any:
        for chunk in self._chunks:
            yield chunk


def _event(kind: str, **data: Any) -> bytes:
    return f"event: {kind}\ndata: {json.dumps({'type': kind} | data)}\n\n".encode()


_FINAL_USAGE = {
    key: USAGE[key] for key in ("input_tokens", "cache_creation_input_tokens", "output_tokens")
}
_FINAL_COST = settled_nanos(normalize(_FINAL_USAGE), load_catalog().price(MODEL))


def _finished(*, joined: bool = False) -> list[bytes]:
    start = {"id": "msg_unit", "model": MODEL, "usage": USAGE | {"output_tokens": 1}}
    delta = _event("content_block_delta", index=0, delta={"type": "text_delta", "text": "ok"})
    last = _event("message_delta", delta={"stop_reason": "end_turn"}, usage=_FINAL_USAGE)
    stop = _event("message_stop")
    chunks = [_event("message_start", message=start), delta]
    return [*chunks, last + stop] if joined else [*chunks, last, stop]


def _admit(proxy: Harness) -> tuple[AttemptBinding, str]:
    binding, _ = proxy.attempt()
    request_id = f"unit-{len(proxy.gateway.audit)}"
    proxy.gateway.admitter.admit(
        binding, request_id, model=MODEL, prompt_tokens=100, max_tokens=1024
    )
    proxy.ledger.mark_sent(request_id)
    hooks._admitted[request_id] = binding
    return binding, request_id


async def _drive(request_id: str, stream: Stream, *, stop_after: int | None = None) -> list[Any]:
    """Run the hook over a stream, recording the ledger state seen as each chunk is delivered."""
    seen: list[Any] = []
    iterator = hooks.async_post_call_streaming_iterator_hook(
        None,  # type: ignore[arg-type]
        stream,
        {"litellm_call_id": request_id, "litellm_logging_obj": stream.logging},
    )
    async for chunk in iterator:
        seen.append((chunk, current().ledger.record(request_id).state))
        if stop_after is not None and len(seen) == stop_after:
            await iterator.aclose()
            break
    return seen


def _success_event(request_id: str, **extra: Any) -> dict[str, Any]:
    return {"litellm_call_id": request_id, "stream": True} | extra


def _finish_callbacks(request_id: str, **extra: Any) -> None:
    asyncio.run(
        hooks.async_log_success_event(_success_event(request_id, **extra), None, None, None)
    )


@pytest.mark.parametrize("joined", [False, True])
def test_a_stream_is_settled_before_its_last_chunk_is_delivered(
    proxy: Harness, health: HealthCalls, joined: bool
) -> None:
    binding, request_id = _admit(proxy)
    seen = asyncio.run(_drive(request_id, Stream(_finished(joined=joined))))
    assert seen[-2][1] is RequestState.SENT
    assert seen[-1][1] is RequestState.SETTLED
    _finish_callbacks(request_id)
    (settled,) = _audit_of(proxy, "settled")
    assert settled["provider_request_id"] == "req_unit"
    assert _audit_of(proxy, "unknown") == []
    allowance = proxy.ledger.allowance(binding.attempt_scope)
    assert (allowance.reserved, allowance.settled) == (0, _FINAL_COST)
    assert settled["settled"] == _FINAL_COST
    assert health.calls == [("answered", binding.attempt_scope)]


def test_the_final_event_split_across_chunks_settles_when_it_completes(
    proxy: Harness, health: HealthCalls
) -> None:
    binding, request_id = _admit(proxy)
    *head, stop = _finished()
    stop_a, stop_b = stop[:20], stop[20:]
    seen = asyncio.run(_drive(request_id, Stream([*head, stop_a, stop_b])))
    assert [state for _, state in seen[-2:]] == [RequestState.SENT, RequestState.SETTLED]
    _finish_callbacks(request_id)
    assert len(_audit_of(proxy, "settled")) == 1
    assert health.calls == [("answered", binding.attempt_scope)]


def test_a_stream_without_final_usage_is_unknown(proxy: Harness, health: HealthCalls) -> None:
    binding, request_id = _admit(proxy)
    seen = asyncio.run(_drive(request_id, Stream([*_finished()[:2], _event("message_stop")])))
    assert all(state is RequestState.SENT for _, state in seen)
    _finish_callbacks(request_id)
    assert _audit_of(proxy, "settled") == []
    assert len(_audit_of(proxy, "unknown")) == 1
    assert proxy.ledger.allowance(binding.attempt_scope).settled == 0
    assert health.calls == [("away", binding.attempt_scope)]


def test_a_stream_with_no_provider_request_id_is_left_to_the_success_callback(
    proxy: Harness, health: HealthCalls
) -> None:
    binding, request_id = _admit(proxy)
    seen = asyncio.run(_drive(request_id, Stream(_finished(), request_id=None)))
    assert all(state is RequestState.SENT for _, state in seen)
    _finish_callbacks(request_id, response_headers={"request-id": "req_late"})
    (settled,) = _audit_of(proxy, "settled")
    assert settled["provider_request_id"] == "req_late"
    assert health.calls == [("answered", binding.attempt_scope)]


def test_a_client_that_leaves_after_the_final_usage_is_settled_at_its_cost(
    proxy: Harness, health: HealthCalls
) -> None:
    binding, request_id = _admit(proxy)
    chunks = _finished()
    asyncio.run(_drive(request_id, Stream(chunks), stop_after=len(chunks)))
    disconnected = {"litellm_params": {"metadata": {"client_disconnected": True}}}
    _finish_callbacks(request_id, **disconnected)
    assert len(_audit_of(proxy, "settled")) == 1
    assert _audit_of(proxy, "unknown") == []
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == 0
    assert health.calls == [("answered", binding.attempt_scope)]


def test_a_failure_reported_after_the_stream_settled_changes_nothing(
    proxy: Harness, health: HealthCalls
) -> None:
    binding, request_id = _admit(proxy)
    asyncio.run(_drive(request_id, Stream(_finished())))
    error = litellm.exceptions.APIConnectionError("cut", "anthropic", MODEL)
    failed = {"litellm_call_id": request_id, "exception": error}
    asyncio.run(hooks.async_log_failure_event(failed, None, None, None))
    asyncio.run(
        hooks.async_post_call_failure_hook(
            {"litellm_call_id": request_id},
            error,
            None,  # type: ignore[arg-type]
        )
    )
    assert len(_audit_of(proxy, "settled")) == 1
    assert _audit_of(proxy, "unknown") == []
    allowance = proxy.ledger.allowance(binding.attempt_scope)
    assert (allowance.reserved, allowance.settled) == (0, _FINAL_COST)
    assert health.calls == [("answered", binding.attempt_scope)]


def test_a_settlement_that_raises_leaves_the_request_unknown_and_the_stream_whole(
    proxy: Harness, health: HealthCalls, monkeypatch: pytest.MonkeyPatch
) -> None:
    binding, request_id = _admit(proxy)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("ledger offline")

    monkeypatch.setattr(proxy.gateway.admitter, "settle", broken)
    chunks = _finished()
    seen = asyncio.run(_drive(request_id, Stream(chunks)))
    assert [chunk for chunk, _ in seen] == chunks
    _finish_callbacks(request_id)
    assert _audit_of(proxy, "settled") == []
    (unknown,) = _audit_of(proxy, "unknown")
    assert "ledger offline" in unknown["reason"]
    allowance = proxy.ledger.allowance(binding.attempt_scope)
    assert allowance.reserved > 0
    assert allowance.settled == 0
    assert health.calls == [("answered", binding.attempt_scope)]


RATE_LIMIT = (429, "rate_limit_error", "Number of request tokens has exceeded your rate limit.")


@pytest.mark.parametrize("stream", [False, True])
def test_a_rate_limit_is_waited_out_by_the_request_and_holds_nothing(
    proxy: Harness, stream: bool
) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failures_left = 1
    proxy.upstream.failing_headers = {"retry-after": "1"}
    started_at = time.monotonic()
    response = proxy.post(token, stream=stream)
    assert response.status_code == 200, response.text
    assert time.monotonic() - started_at >= 1
    assert len(proxy.upstream.sent()) == 2
    proxy.events("settled")
    scope = binding.attempt_scope
    assert proxy.gateway.rate_limit_waits[scope] == 1
    assert proxy.gateway.provider_faults.get(scope) is None
    assert _last_outcome(proxy, binding) == "answered"
    assert proxy.gateway.limits.get(scope) is None
    assert proxy.ledger.allowance(scope).reserved == 0
    assert proxy.ledger.allowance(scope).settled > 0
    assert len(proxy.events("settled")) == 1
    assert proxy.gateway.rate_limit_waits.keys() == {scope}


def test_a_rate_limit_the_request_cannot_wait_out_ends_as_the_provider_away(
    proxy: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(provider_relay, "TOTAL_WAIT", 2.5)
    binding, token = proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": "1"}
    assert proxy.post(token).status_code == 429
    assert _last_outcome(proxy, binding) == "away"
    scope = binding.attempt_scope
    assert proxy.gateway.rate_limit_waits[scope] == 1
    assert proxy.gateway.provider_faults[scope] == "away"
    assert len(proxy.upstream.sent()) == 2


def test_a_retry_after_longer_than_the_longest_wait_is_not_waited(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": str(int(provider_relay.LONGEST_WAIT) + 1)}
    assert proxy.post(token).status_code == 429
    assert _last_outcome(proxy, binding) == "away"
    assert proxy.gateway.rate_limit_waits[binding.attempt_scope] == 0
    assert len(proxy.upstream.sent()) == 1


def test_a_spend_cap_is_not_waited_out_even_with_a_retry_after(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = CAP
    proxy.upstream.failing_headers = {"retry-after": "1"}
    assert proxy.post(token).status_code == 429
    assert _last_outcome(proxy, binding) == "limited"
    assert proxy.gateway.rate_limit_waits[binding.attempt_scope] == 0
    assert len(proxy.upstream.sent()) == 1


def test_an_outage_is_not_waited_out_even_with_a_retry_after(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = (529, "overloaded_error")
    proxy.upstream.failing_headers = {"retry-after": "1"}
    assert proxy.post(token).status_code == 529
    assert _last_outcome(proxy, binding) == "away"
    assert proxy.gateway.rate_limit_waits[binding.attempt_scope] == 0
    assert len(proxy.upstream.sent()) == 1


@pytest.mark.parametrize(
    ("headers", "retries", "least", "most"),
    [
        ({}, 0, 1, 1.25),
        ({}, 2, 4, 5),
        ({"retry-after": "7"}, 0, 7, 8.75),
        ({"retry-after": "1"}, 3, 8, 10),
        ({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"}, 0, 1, 1.25),
    ],
)
def test_a_wait_is_never_shorter_than_retry_after_or_the_backoff(
    headers: dict[str, str], retries: int, least: float, most: float
) -> None:
    for _ in range(50):
        asked = provider_relay.retry_after(headers)
        assert asked is not None
        assert least <= provider_relay.wait_before_retry(asked, retries) <= most


def test_a_retry_after_given_as_a_date_is_the_seconds_until_it() -> None:
    date = format_datetime(datetime.now(UTC) + timedelta(seconds=30), usegmt=True)
    asked = provider_relay.retry_after({"retry-after": date})
    assert asked is not None
    assert 28 <= asked <= 30


def test_a_retry_after_that_is_neither_a_number_nor_a_date_is_not_waited(proxy: Harness) -> None:
    binding, token = proxy.attempt()
    assert provider_relay.retry_after({"retry-after": "soon"}) is None
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": "soon"}
    assert proxy.post(token).status_code == 429
    assert proxy.gateway.rate_limit_waits[binding.attempt_scope] == 0
    assert len(proxy.upstream.sent()) == 1


def test_the_retried_request_is_the_first_one_again(proxy: Harness) -> None:
    _, token = proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failures_left = 1
    proxy.upstream.failing_headers = {"retry-after": "1"}
    assert proxy.post(token, "same words").status_code == 200
    first, second = proxy.upstream.sent()
    assert first["body"] == second["body"]
    assert first["query"] == second["query"]
    assert first["headers"] == second["headers"] | {"host": first["headers"]["host"]}
    assert "x-relay-attempt" not in first["headers"]


@pytest.mark.parametrize("scope", [None, "attempt:unknown/none/a0", ""])
def test_a_request_not_tagged_with_an_admitted_attempt_is_not_retried(
    proxy: Harness, scope: str | None
) -> None:
    proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": "1"}
    headers = {} if scope is None else {provider_relay.ATTEMPT_HEADER: scope}
    with run_app(provider_relay.relay_app(proxy.upstream_url)) as port:
        answer = httpx.post(
            f"http://127.0.0.1:{port}/v1/messages",
            json={"model": MODEL, "max_tokens": 5, "messages": []},
            headers=headers,
        )
    assert answer.status_code == 429
    assert len(proxy.upstream.sent()) == 1
    assert not proxy.gateway.rate_limit_waits


def test_a_revoked_attempt_is_not_retried(proxy: Harness) -> None:
    binding, _ = proxy.attempt()
    proxy.gateway.record("admitted", binding.attempt_scope)
    proxy.gateway.revoke(binding.attempt_scope)
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": "1"}
    with run_app(provider_relay.relay_app(proxy.upstream_url)) as port:
        answer = httpx.post(
            f"http://127.0.0.1:{port}/v1/messages",
            json={"model": MODEL, "max_tokens": 5, "messages": []},
            headers={provider_relay.ATTEMPT_HEADER: binding.attempt_scope},
        )
    assert answer.status_code == 429
    assert len(proxy.upstream.sent()) == 1


def test_repeated_response_headers_survive_the_relay() -> None:
    answer = httpx.Response(
        200, headers=[("set-cookie", "a=1"), ("set-cookie", "b=2"), ("content-length", "0")]
    )
    kept = provider_relay._returned(answer)
    assert [value for name, value in kept if name == b"set-cookie"] == [b"a=1", b"b=2"]
    assert b"content-length" not in [name for name, _ in kept]


def test_an_attempt_that_ends_while_its_request_waits_stops_the_wait_and_settles(
    proxy: Harness, proxy_url: str
) -> None:
    binding, token = proxy.attempt()
    scope = binding.attempt_scope
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": "3"}
    body = {"model": MODEL, "max_tokens": 1024, "messages": [{"role": "user", "content": "hi"}]}
    payload = json.dumps(body).encode()
    head = {"Host": "x", "Content-Type": "application/json", "Content-Length": str(len(payload))}
    head |= HEADERS | {"Authorization": f"Bearer {token}"}
    lines = "".join(f"{name}: {value}\r\n" for name, value in head.items())
    port = int(proxy_url.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port)) as wire:
        wire.sendall(f"POST /v1/messages?beta=true HTTP/1.1\r\n{lines}\r\n".encode() + payload)
        _wait_until(lambda: proxy.gateway.rate_limit_waits[scope] == 1, "the relay to wait", 20)
    _wait_until(lambda: proxy.ledger.allowance(scope).reserved == 0, "the reservation to clear", 10)
    assert proxy.ledger.allowance(scope).settled == 0
    time.sleep(5)
    assert len(proxy.upstream.sent()) == 1


def _sent_request(proxy: Harness, binding: AttemptBinding, name: str) -> str:
    scopes = binding.scopes
    proxy.ledger.reserve(name, scopes, 1_000, exclusive_scope=binding.attempt_scope)
    proxy.ledger.mark_sent(name)
    return name


@pytest.mark.parametrize("request_id", [None, "", "never-admitted"])
def test_abandoning_without_a_known_request_changes_nothing(
    proxy: Harness, request_id: str | None
) -> None:
    binding, _ = proxy.attempt()
    held = _sent_request(proxy, binding, "r-held")
    proxy.gateway.abandoned(binding.attempt_scope, request_id)
    assert proxy.ledger.record(held).state is RequestState.SENT
    assert proxy.ledger.allowance(binding.attempt_scope).reserved == 1_000


def test_abandoning_a_request_of_another_attempt_changes_nothing(proxy: Harness) -> None:
    mine, _ = proxy.attempt()
    other, _ = proxy.attempt()
    held = _sent_request(proxy, other, "r-other")
    proxy.gateway.abandoned(mine.attempt_scope, held)
    assert proxy.ledger.record(held).state is RequestState.SENT
    assert not proxy.gateway.audit


def test_abandoning_settles_at_nothing_once_and_audits_either_order(proxy: Harness) -> None:
    binding, _ = proxy.attempt()
    scope = binding.attempt_scope
    sent = _sent_request(proxy, binding, "r-sent")
    proxy.gateway.abandoned(scope, sent)
    proxy.gateway.abandoned(scope, sent)
    assert proxy.ledger.record(sent).state is RequestState.SETTLED
    assert [entry["request_id"] for entry in proxy.gateway.audit] == [sent]
    assert proxy.gateway.tally[scope]["settled"] == 1

    unknown = _sent_request(proxy, binding, "r-unknown")
    proxy.ledger.mark_unknown(unknown, "the client left")
    proxy.gateway.abandoned(scope, unknown)
    proxy.gateway.abandoned(scope, unknown)
    assert proxy.ledger.record(unknown).state is RequestState.SETTLED
    assert [entry["request_id"] for entry in proxy.gateway.audit] == [sent, unknown]
    assert all(entry["event"] == "settled" for entry in proxy.gateway.audit)
    assert proxy.ledger.allowance(scope).reserved == 0


@pytest.mark.parametrize("said", ["nan", "NaN", "inf", "-inf", "Infinity"])
def test_a_retry_after_that_is_not_finite_is_not_waited(proxy: Harness, said: str) -> None:
    assert provider_relay.retry_after({"retry-after": said}) is None
    binding, token = proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failing_headers = {"retry-after": said}
    assert proxy.post(token).status_code == 429
    assert proxy.gateway.rate_limit_waits[binding.attempt_scope] == 0
    assert len(proxy.upstream.sent()) == 1


def test_the_relays_own_headers_never_reach_the_provider_whatever_a_worker_sends(
    proxy: Harness,
) -> None:
    binding, token = proxy.attempt()
    proxy.upstream.failing = RATE_LIMIT
    proxy.upstream.failures_left = 1
    proxy.upstream.failing_headers = {"retry-after": "1"}
    response = proxy.client.post(
        "/v1/messages?beta=true",
        json={"model": MODEL, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]},
        headers=HEADERS
        | {
            "Authorization": f"Bearer {token}",
            provider_relay.ATTEMPT_HEADER: "attempt:r1/lean-proof/a999",
            provider_relay.REQUEST_HEADER: "forged",
        },
    )
    assert response.status_code == 200, response.text
    for sent in proxy.upstream.sent():
        assert provider_relay.ATTEMPT_HEADER not in sent["headers"]
        assert provider_relay.REQUEST_HEADER not in sent["headers"]
    assert proxy.gateway.rate_limit_waits.keys() == {binding.attempt_scope}
