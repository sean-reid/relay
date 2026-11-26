"""Metered checks against the real provider. They spend real money, a cent or two per run.

Run with RELAY_LIVE=1 and RELAY_PROVIDER_API_KEY set. The agent job also needs the agent SDK:
    uv run --with claude-agent-sdk pytest packages/gateway/tests/test_live.py -s
"""

import asyncio
import os
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anthropic
import pytest
import uvicorn
import yaml

from relay_gateway.admission import AttemptBinding
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import settled_nanos
from relay_gateway.ledger import MemoryLedger
from relay_gateway.provider_count import provider_counter
from relay_gateway.proxy_config import PROVIDER_KEY_ENV, render_config
from relay_gateway.runtime import Gateway, configure
from relay_gateway.usage import normalize

pytestmark = pytest.mark.skipif(
    not (os.environ.get("RELAY_LIVE") and os.environ.get(PROVIDER_KEY_ENV)),
    reason="live provider checks are opt-in",
)
MODEL = "claude-haiku-5-5"


class Live:
    def __init__(self, base_url: str, gateway: Gateway, ledger: MemoryLedger) -> None:
        self.base_url = base_url
        self.gateway = gateway
        self.ledger = ledger

    def attempt(self, name: str, max_output_tokens: int) -> tuple[AttemptBinding, str]:
        binding = AttemptBinding(
            run_id="live",
            task_id="probe",
            attempt_id=name,
            month=datetime.now(UTC).strftime("%Y-%m"),
            model=MODEL,
            max_output_tokens=max_output_tokens,
        )
        for scope in binding.scopes:
            self.ledger.set_limit(scope, 10**9)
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


def _wait(live: Live, scope: str, event: str) -> list[dict[str, Any]]:
    deadline = time.time() + 15
    while time.time() < deadline and not live.audit(scope, event):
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


def test_a_real_agent_job_is_fully_accounted(live: Live, tmp_path: Path) -> None:
    sdk = pytest.importorskip("claude_agent_sdk")
    binding, token = live.attempt("agent", 8_192)
    os.environ.pop("ANTHROPIC_API_KEY", None)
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
        env={
            "ANTHROPIC_BASE_URL": live.base_url,
            "ANTHROPIC_AUTH_TOKEN": token,
            "ANTHROPIC_API_KEY": "",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": MODEL,
            "ANTHROPIC_DEFAULT_SONNET_MODEL": MODEL,
            "ANTHROPIC_DEFAULT_OPUS_MODEL": MODEL,
            "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "8192",
            "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
            "CLAUDE_AGENT_SDK_DISABLE_BUILTIN_AGENTS": "1",
        },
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
