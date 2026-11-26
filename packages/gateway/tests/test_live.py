"""Metered checks against the real provider. They spend real money: a cent or two per test,
except the long-context request at five to six cents and the multi-turn agent job at a few cents.

Run with RELAY_LIVE=1 and RELAY_PROVIDER_API_KEY set. The agent job also needs the agent SDK:
    uv run --with claude-agent-sdk pytest packages/gateway/tests/test_live.py -s
"""

import asyncio
import os
import signal
import socket
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import pytest
import uvicorn
import yaml

from relay_domain.money import ceil_nanos
from relay_gateway.admission import AttemptBinding
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import settled_nanos
from relay_gateway.ledger import MemoryLedger
from relay_gateway.provider_count import provider_counter
from relay_gateway.proxy_auth import BINDING_KEY
from relay_gateway.proxy_config import PROVIDER_KEY_ENV, render_config
from relay_gateway.proxy_hooks import hooks
from relay_gateway.runtime import Gateway, configure
from relay_gateway.usage import normalize

pytestmark = pytest.mark.skipif(
    not (os.environ.get("RELAY_LIVE") and os.environ.get(PROVIDER_KEY_ENV)),
    reason="live provider checks are opt-in",
)
MODEL = "claude-haiku-5-5"
ATTEMPT_LIMIT = 100_000_000
MAX_TURNS = 12


class Live:
    def __init__(self, base_url: str, gateway: Gateway, ledger: MemoryLedger) -> None:
        self.base_url = base_url
        self.gateway = gateway
        self.ledger = ledger

    def attempt(
        self, name: str, max_output_tokens: int, limit: int = ATTEMPT_LIMIT
    ) -> tuple[AttemptBinding, str]:
        binding = AttemptBinding(
            run_id="live",
            task_id="probe",
            attempt_id=name,
            month=datetime.now(UTC).strftime("%Y-%m"),
            model=MODEL,
            max_output_tokens=max_output_tokens,
        )
        for scope in binding.scopes:
            self.ledger.set_limit(scope, limit if scope == binding.attempt_scope else 10**9)
        now = datetime.now(UTC)
        token = self.gateway.credentials.issue(binding, now + timedelta(minutes=10), now=now)
        return binding, token

    def audit(self, attempt_scope: str, event: str) -> list[dict[str, Any]]:
        return [
            entry
            for entry in self.gateway.audit
            if entry["attempt"] == attempt_scope and entry["event"] == event
        ]


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Live]:
    catalog = load_catalog()
    path: Path = tmp_path_factory.mktemp("live") / "config.yaml"
    path.write_text(yaml.safe_dump(render_config(catalog)))
    os.environ.update(
        CONFIG_FILE_PATH=str(path),
        LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY="true",
        LITELLM_TELEMETRY="False",
    )
    os.environ.pop("DATABASE_URL", None)
    ledger = MemoryLedger({})
    counter = provider_counter(anthropic.AsyncAnthropic(api_key=os.environ[PROVIDER_KEY_ENV]))
    gateway = Gateway(catalog=catalog, ledger=ledger, count_tokens=counter)
    configure(gateway)

    from litellm.proxy import proxy_server

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    server = uvicorn.Server(
        uvicorn.Config(proxy_server.app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield Live(f"http://127.0.0.1:{port}", gateway, ledger)
    server.should_exit = True
    thread.join(timeout=10)


class TimedAudit(deque[dict[str, Any]]):
    """The gateway's audit trail, with the monotonic time each entry was written."""

    def append(self, entry: dict[str, Any]) -> None:
        super().append(entry | {"t": time.monotonic()})


_BLANKED_FOR_AGENT = (
    PROVIDER_KEY_ENV,
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "ALL_PROXY",
    "https_proxy",
    "http_proxy",
    "all_proxy",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
)


def _agent_env(live: Live, token: str, tmp_path: Path, max_output_tokens: int) -> dict[str, str]:
    return {
        "ANTHROPIC_BASE_URL": live.base_url,
        "ANTHROPIC_AUTH_TOKEN": token,
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": MODEL,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": MODEL,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": MODEL,
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(max_output_tokens),
        "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
        **dict.fromkeys(_BLANKED_FOR_AGENT, ""),
    }


def _wait(live: Live, scope: str, event: str, count: int = 1) -> list[dict[str, Any]]:
    deadline = time.time() + 15
    while time.time() < deadline and len(live.audit(scope, event)) < count:
        time.sleep(0.1)
    return live.audit(scope, event)


def test_a_real_streamed_request_settles_at_the_price_of_its_real_usage(live: Live) -> None:
    binding, token = live.attempt("stream", 256)
    client = anthropic.Anthropic(
        base_url=live.base_url, auth_token=token, api_key=None, max_retries=0
    )
    system: list[anthropic.types.TextBlockParam] = [
        {
            "type": "text",
            "text": "You are terse. " + "Reference text. " * 900,
            "cache_control": {"type": "ephemeral"},
        }
    ]
    with client.messages.stream(
        model=MODEL,
        max_tokens=64,
        system=system,
        messages=[{"role": "user", "content": "Reply with the single word: ok"}],
    ) as stream:
        message = stream.get_final_message()

    (admitted,) = live.audit(binding.attempt_scope, "admitted")
    (settled,) = _wait(live, binding.attempt_scope, "settled")
    usage = normalize(message.usage.model_dump())
    assert admitted["counted_by"] == "provider"
    assert admitted["prompt_tokens"] == usage.prompt_tokens
    assert settled["settled"] == settled_nanos(usage, load_catalog().price(MODEL))
    assert settled["settled"] <= admitted["reserved"]
    assert settled["provider_request_id"].startswith("req_")
    assert (settled["response_model"], settled["model_matches"]) == (message.model, True)
    print(f"\nstream: reserved {admitted['reserved']} settled {settled['settled']} nanodollars")


def test_a_real_agent_job_is_fully_accounted(
    live: Live, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = pytest.importorskip("claude_agent_sdk")
    binding, token = live.attempt("agent", 8_192)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    workdir = tmp_path / "work"
    workdir.mkdir()
    options = sdk.ClaudeAgentOptions(
        model=MODEL,
        cwd=str(workdir),
        tools=[],
        setting_sources=[],
        strict_mcp_config=True,
        permission_mode="dontAsk",
        max_turns=1,
        env=_agent_env(live, token, tmp_path, 8_192),
    )

    async def run() -> Any:
        result = None
        async for message in sdk.query(prompt="Reply with the single word: ok", options=options):
            if isinstance(message, sdk.ResultMessage):
                result = message
        return result

    result = asyncio.run(run())
    assert result is not None
    time.sleep(2)
    scope = binding.attempt_scope
    settled = live.audit(scope, "settled")
    refused = live.audit(scope, "refused")
    unknown = live.audit(scope, "unknown")
    total = sum(entry["settled"] for entry in settled)
    print(
        f"\nagent: subtype={result.subtype} is_error={result.is_error} "
        f"sdk_estimate_usd={result.total_cost_usd} ledger_usd={total / 10**9:.6f}\n"
        f"  admitted={len(live.audit(scope, 'admitted'))} settled={len(settled)} "
        f"unknown={len(unknown)} refused={[entry['reason'] for entry in refused]}\n"
        f"  models={sorted({entry['response_model'] for entry in settled})} "
        f"counted_by={sorted({entry['counted_by'] for entry in live.audit(scope, 'admitted')})}"
    )
    assert not result.is_error, result
    assert settled
    assert unknown == []
    allowance = live.ledger.allowance(scope)
    assert (allowance.reserved, allowance.settled) == (0, total)
    assert all(entry["model_matches"] for entry in settled)


# Published prices for claude-haiku-5-5, USD per million tokens, from the provider's pricing page.
_PUBLISHED = {
    "up to 100k": {"input": "0.10", "write_5m": "0.125", "read": "0.01", "output": "0.50"},
    "over 100k": {"input": "0.50", "write_5m": "0.625", "read": "0.05", "output": "2.50"},
}


_TOKEN_KEYS = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
)


def _published_nanos(usage: dict[str, int | None]) -> int:
    counts = {key: usage.get(key) or 0 for key in _TOKEN_KEYS}
    prompt = (
        counts["input_tokens"]
        + counts["cache_creation_input_tokens"]
        + counts["cache_read_input_tokens"]
    )
    rates = {
        k: Decimal(v)
        for k, v in _PUBLISHED["over 100k" if prompt > 100_000 else "up to 100k"].items()
    }
    per_million = Decimal(1_000_000)
    return ceil_nanos(
        (
            counts["input_tokens"] * rates["input"]
            + counts["cache_creation_input_tokens"] * rates["write_5m"]
            + counts["cache_read_input_tokens"] * rates["read"]
            + counts["output_tokens"] * rates["output"]
        )
        / per_million
    )


def _complete(live: Live, token: str, **request: Any) -> anthropic.types.Message:
    client = anthropic.Anthropic(
        base_url=live.base_url, auth_token=token, api_key=None, max_retries=0, timeout=300
    )
    message: anthropic.types.Message = client.messages.create(model=MODEL, **request)
    return message


def test_cache_markers_are_priced_at_the_write_and_read_rates(live: Live) -> None:
    binding, token = live.attempt("cache", 64)
    scope = binding.attempt_scope
    nonce = uuid.uuid4().hex
    text = f"Cache probe {nonce}. " + "".join(
        f"Entry {i} is a fixed line of filler. " for i in range(400)
    )
    system: list[anthropic.types.TextBlockParam] = [
        {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}
    ]
    request: dict[str, Any] = {
        "max_tokens": 16,
        "system": system,
        "messages": [{"role": "user", "content": "Reply with the single word: ok"}],
    }
    price = load_catalog().price(MODEL)
    first = _complete(live, token, **request).usage.model_dump()
    assert first["cache_creation_input_tokens"] > 0, first
    assert first["cache_read_input_tokens"] == 0, first
    second = _complete(live, token, **request).usage.model_dump()
    assert second["cache_read_input_tokens"] > 0, second
    assert second["cache_creation_input_tokens"] == 0, second

    settled = [entry["settled"] for entry in _wait(live, scope, "settled", 2)]
    for usage, nanos in zip((first, second), settled, strict=True):
        assert nanos == settled_nanos(normalize(usage), price)
        assert nanos == _published_nanos(usage)
    print(
        f"\ncache: write usage {first['cache_creation_input_tokens']} tokens settled {settled[0]}; "
        f"read usage {second['cache_read_input_tokens']} tokens settled {settled[1]} nanodollars"
    )


def test_a_prompt_over_the_tier_threshold_settles_at_the_higher_rates(live: Live) -> None:
    binding, token = live.attempt("long", 64, 80_000_000)
    scope = binding.attempt_scope
    price = load_catalog().price(MODEL)
    text = "".join(f"Line {i} of the filler text is plain and ordinary.\n" for i in range(5_100))
    message = _complete(
        live,
        token,
        max_tokens=16,
        messages=[{"role": "user", "content": text + "Reply with the single word: ok"}],
    )
    usage = message.usage.model_dump()
    prompt_tokens = normalize(usage).prompt_tokens
    assert prompt_tokens > 100_000, usage
    (admitted,) = live.audit(scope, "admitted")
    (settled,) = _wait(live, scope, "settled")
    assert settled["settled"] == _published_nanos(usage)
    assert settled["settled"] == settled_nanos(normalize(usage), price)
    assert settled["settled"] <= admitted["reserved"]
    print(
        f"\nlong: prompt {prompt_tokens} tokens, reserved {admitted['reserved']} "
        f"settled {settled['settled']} nanodollars"
    )


@pytest.fixture
def traced(live: Live, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every request that reaches the gateway's pre-call hook, with its arrival time and shape."""
    arrivals: list[dict[str, Any]] = []
    original = hooks.async_pre_call_hook

    async def record(
        user_api_key_dict: Any, cache: Any, data: dict[str, Any], call_type: str
    ) -> dict[str, Any]:
        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        arrivals.append(
            {
                "attempt": AttemptBinding.model_validate(
                    user_api_key_dict.metadata[BINDING_KEY]
                ).attempt_scope,
                "request_id": data["litellm_call_id"],
                "t": time.monotonic(),
                "class": next(
                    (value for name, value in headers.items() if "class" in name.lower()), None
                ),
                "tools": len(data.get("tools") or ()),
                "max_tokens": data.get("max_tokens"),
                "stream": data.get("stream"),
                "system": _first_text(data.get("system")),
                "user": str(data["messages"][-1]["content"])[:80],
            }
        )
        return await original(user_api_key_dict, cache, data, call_type)

    monkeypatch.setattr(hooks, "async_pre_call_hook", record)
    monkeypatch.setattr(live.gateway, "audit", TimedAudit(maxlen=10_000))
    return arrivals


def _process_table() -> dict[int, int]:
    """Every process's parent, by pid. Empty when ps is unavailable."""
    try:
        found = subprocess.run(
            ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False
        )
    except OSError:
        return {}
    pairs = [line.split() for line in found.stdout.splitlines()]
    return {int(pid): int(parent) for pid, parent in (p for p in pairs if len(p) == 2)}


def _children_of_self() -> set[int]:
    return {pid for pid, parent in _process_table().items() if parent == os.getpid()}


def _stop(roots: set[int]) -> None:
    """Terminate these processes and their descendants, escalating to a kill after a few seconds."""
    table = _process_table()
    doomed = set(roots)
    while grown := {pid for pid, parent in table.items() if parent in doomed} - doomed:
        doomed |= grown
    for sig in (signal.SIGTERM, signal.SIGKILL):
        alive = {pid for pid in doomed if _alive(pid)}
        for pid in alive:
            try:
                os.kill(pid, sig)
            except OSError:
                continue
        deadline = time.monotonic() + 3
        while alive and time.monotonic() < deadline:
            alive = {pid for pid in alive if _alive(pid)}
            time.sleep(0.1)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _wait_resolved(live: Live, scope: str, arrivals: list[dict[str, Any]]) -> None:
    """Wait until every request that reached the gateway has an outcome in the audit trail."""
    pending = {arrival["request_id"] for arrival in arrivals}
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        done = {
            entry["request_id"]
            for entry in live.gateway.audit
            if entry["attempt"] == scope and entry["event"] in ("settled", "unknown", "refused")
        }
        if pending <= done:
            return
        time.sleep(0.1)
    pytest.fail(f"{len(pending - done)} requests had no outcome 20s after the job ended")


def _first_text(system: Any) -> str:
    if isinstance(system, list) and system and isinstance(system[0], dict):
        return str(system[-1].get("text", ""))[:80]
    return str(system or "")[:80]


def _concurrency(
    arrivals: list[dict[str, Any]], audit: list[dict[str, Any]]
) -> tuple[int, list[float]]:
    """Peak requests from one attempt in flight at once, and how long each one took to resolve."""
    ends = {
        entry["request_id"]: entry["t"]
        for entry in audit
        if entry["event"] in ("settled", "unknown", "refused")
    }
    edges = sorted(
        [(arrival["t"], 1) for arrival in arrivals]
        + [
            (ends[arrival["request_id"]], -1)
            for arrival in arrivals
            if arrival["request_id"] in ends
        ]
    )
    running = peak = 0
    for _, step in edges:
        running += step
        peak = max(peak, running)
    spans = [ends[a["request_id"]] - a["t"] for a in arrivals if a["request_id"] in ends]
    return peak, spans


def test_a_multi_turn_agent_job_with_tools_is_fully_accounted(
    live: Live, traced: list[dict[str, Any]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = pytest.importorskip("claude_agent_sdk")
    binding, token = live.attempt("tools", 8_192)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    workdir = tmp_path / "work"
    workdir.mkdir()
    inside = f"{workdir.resolve()}/**"
    (workdir / "a.txt").write_text("12\n7\n30\n")
    (workdir / "b.txt").write_text("5\n18\n9\n")
    options = sdk.ClaudeAgentOptions(
        model=MODEL,
        cwd=str(workdir),
        tools=["Read", "Write", "Bash"],
        allowed_tools=[
            f"Read(/{inside})",
            f"Edit(/{inside})",
            "Bash(sort -n -c total.txt)",
            "Bash(wc -l < total.txt)",
            "Bash(wc -l total.txt)",
        ],
        setting_sources=[],
        strict_mcp_config=True,
        permission_mode="dontAsk",
        max_turns=MAX_TURNS,
        env=_agent_env(live, token, tmp_path, 8_192),
    )
    prompt = (
        "Read a.txt and b.txt in the current directory, each holding one number per line. "
        "Write total.txt with every number from both files sorted ascending, one per line. "
        "Then run `sort -n -c total.txt && wc -l < total.txt` and reply with the line count."
    )

    before = _children_of_self()
    agent_pids: set[int] = set()

    async def run() -> Any:
        result = None
        async for message in sdk.query(prompt=prompt, options=options):
            agent_pids.update(_children_of_self() - before)
            if isinstance(message, sdk.ResultMessage):
                result = message
        return result

    scope = binding.attempt_scope
    started = time.monotonic()
    timed_out = False
    finished = False
    result = None
    try:
        result = asyncio.run(asyncio.wait_for(run(), timeout=300))
        finished = True
    except TimeoutError:
        timed_out = True
    finally:
        live.gateway.revoke(scope)
        if not finished:
            _stop(agent_pids | (_children_of_self() - before))
    mine = [arrival for arrival in traced if arrival["attempt"] == scope]
    _wait_resolved(live, scope, mine)
    audit = [entry for entry in live.gateway.audit if entry["attempt"] == scope]
    by_event = {
        event: [entry for entry in audit if entry["event"] == event]
        for event in ("admitted", "settled", "unknown", "refused")
    }
    total = sum(entry["settled"] for entry in by_event["settled"])
    peak, spans = _concurrency(mine, audit)
    labels = [str(arrival["class"] or arrival["system"][:30]) for arrival in mine]
    print(
        f"\ntools: elapsed={time.monotonic() - started:.1f}s timed_out={timed_out} "
        f"subtype={getattr(result, 'subtype', None)} turns={getattr(result, 'num_turns', None)} "
        f"sdk_estimate_usd={getattr(result, 'total_cost_usd', None)} "
        f"ledger_usd={total / 10**9:.6f}\n"
        f"  requests={len(mine)} admitted={len(by_event['admitted'])} "
        f"settled={len(by_event['settled'])} unknown={len(by_event['unknown'])} "
        f"refused={[(e['reason'], round(e['t'] - started, 1)) for e in by_event['refused']]}\n"
        f"  classes={ {label: labels.count(label) for label in sorted(set(labels))} } "
        f"peak_in_flight_or_waiting={peak}\n"
        f"  shapes={[(a['tools'], a['max_tokens'], a['stream']) for a in mine]}\n"
        f"  seconds_to_resolve={[round(span, 1) for span in spans]}"
    )
    outcomes = {entry["request_id"]: entry for entry in audit if entry["event"] != "admitted"}
    for arrival in mine:
        end = outcomes.get(arrival["request_id"], {})
        print(
            f"  t={arrival['t'] - started:6.2f} end={end.get('t', started) - started:6.2f} "
            f"{end.get('event')} {end.get('reason', '')} tools={arrival['tools']} "
            f"system={arrival['system']!r} user={arrival['user'][:60]!r}"
        )
    assert not timed_out
    assert result is not None
    assert not result.is_error, result
    assert result.total_cost_usd is not None, "the SDK reported no cost estimate"
    assert 0 < len(mine) <= MAX_TURNS + 1, len(mine)
    assert len(mine) == len(by_event["admitted"]) + len(by_event["refused"])
    assert len(by_event["settled"]) == len(by_event["admitted"])
    assert by_event["refused"] == []
    assert peak == 1
    assert by_event["unknown"] == []
    assert not [entry for entry in by_event["settled"] if "provider_error" in entry]
    assert all(entry["settled"] > 0 for entry in by_event["settled"])
    allowance = live.ledger.allowance(scope)
    assert (allowance.reserved, allowance.settled) == (0, total)
    assert total / 10**9 == pytest.approx(result.total_cost_usd, rel=0.05)
    assert (workdir / "total.txt").read_text().split() == ["5", "7", "9", "12", "18", "30"]
