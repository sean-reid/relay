"""Start the gateway inside the calling process and hand out attempt credentials."""

import os
import socket
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

import anthropic
import uvicorn
import yaml

from relay_domain.base import Contract
from relay_gateway.admission import AttemptBinding
from relay_gateway.catalog import load_catalog
from relay_gateway.ledger import MemoryLedger
from relay_gateway.pricing import PriceCatalog
from relay_gateway.provider_count import provider_counter
from relay_gateway.proxy_config import PROVIDER_KEY_ENV, render_config
from relay_gateway.proxy_hooks import hooks, registered
from relay_gateway.runtime import Gateway, TokenCounter, configure

_START_SECONDS = 30
_STOP_SECONDS = 10


class AttemptRevokedError(Exception):
    pass


class AlreadyServingError(RuntimeError):
    pass


_serving = threading.Lock()
_ENV_KEYS = (
    "CONFIG_FILE_PATH",
    "LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY",
    "LITELLM_TELEMETRY",
    "DATABASE_URL",
)


class Limits(Contract):
    """Budget ceilings in nanodollars for the four scopes an attempt draws on."""

    attempt: int
    task: int
    run: int
    month: int


class FundsRefusal(Contract):
    """The first request the gateway refused for lack of funds, and the limit that stopped it."""

    scope: str
    limit: int


class Spent(Contract):
    """What the ledger and audit trail hold for one attempt."""

    nanos: int
    held: int
    requests: int
    refused: int
    unresolved: int
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class Serving:
    gateway: Gateway
    ledger: MemoryLedger
    host: str
    port: int

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    @property
    def catalog(self) -> PriceCatalog:
        return self.gateway.catalog

    def issue(self, binding: AttemptBinding, limits: Limits, ttl: timedelta) -> str:
        """Set the ledger limits for the binding's scopes and mint its credential."""
        if self.gateway.admitter.is_revoked(binding.attempt_scope):
            raise AttemptRevokedError(f"{binding.attempt_scope} was revoked and admits nothing")
        ceilings = (limits.month, limits.run, limits.task, limits.attempt)
        for scope, ceiling in zip(binding.scopes, ceilings, strict=True):
            self.ledger.set_limit(scope, ceiling)
        now = self.gateway.clock()
        return self.gateway.credentials.issue(binding, now + ttl, now=now)

    def revoke(self, binding: AttemptBinding) -> None:
        self.gateway.revoke(binding.attempt_scope)

    def drain(self, binding: AttemptBinding, timeout: float = 15) -> bool:
        """Wait until every admitted request of the attempt has settled or been marked unknown."""
        scope = binding.attempt_scope
        deadline = time.monotonic() + timeout
        while self.ledger.in_flight(scope) or self._open(scope):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)
        return True

    def _open(self, scope: str) -> int:
        events = [
            entry["event"] for entry in tuple(self.gateway.audit) if entry["attempt"] == scope
        ]
        return events.count("admitted") - events.count("settled") - events.count("unknown")

    def funds_refusal(self, binding: AttemptBinding) -> FundsRefusal | None:
        """Read from the gateway's own audit trail, never from anything the sandbox wrote."""
        for entry in tuple(self.gateway.audit):
            if (
                entry["attempt"] == binding.attempt_scope
                and entry["event"] == "refused"
                and entry.get("reason") == "funds"
            ):
                scope = str(entry["scope"])
                return FundsRefusal(scope=scope, limit=self.ledger.allowance(scope).limit)
        return None

    def spent(self, binding: AttemptBinding) -> Spent:
        scope = binding.attempt_scope
        entries = [entry for entry in tuple(self.gateway.audit) if entry["attempt"] == scope]
        settled = [entry for entry in entries if entry["event"] == "settled"]
        return Spent(
            nanos=self.ledger.allowance(scope).settled,
            held=self.ledger.allowance(scope).reserved,
            requests=sum(entry["event"] == "admitted" for entry in entries),
            refused=sum(entry["event"] == "refused" for entry in entries),
            unresolved=len(self.ledger.unresolved(scope)),
            input_tokens=sum(entry.get("input_tokens", 0) for entry in settled),
            output_tokens=sum(entry.get("output_tokens", 0) for entry in settled),
        )


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@contextmanager
def run_app(
    app: Any, host: str = "127.0.0.1", lifespan: Literal["auto", "on", "off"] = "auto"
) -> Iterator[int]:
    """Serve an ASGI app on a free port in a thread, and stop it on exit."""
    port = free_port(host)
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="error", lifespan=lifespan)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + _START_SECONDS
    while not server.started:
        if not thread.is_alive() or time.monotonic() >= deadline:
            server.should_exit = True
            raise RuntimeError(f"the server on {host}:{port} did not start")
        time.sleep(0.02)
    try:
        yield port
    finally:
        server.should_exit = True
        thread.join(timeout=_STOP_SECONDS)


@contextmanager
def serving(
    *,
    host: str = "127.0.0.1",
    api_base: str | None = None,
    count_tokens: TokenCounter | None = None,
    catalog: PriceCatalog | None = None,
) -> Iterator[Serving]:
    """Run the metering proxy in this process on a free port.

    The provider key is read from `RELAY_PROVIDER_API_KEY` here and by the proxy, never passed on.
    Without `count_tokens`, prompt tokens are counted by the provider at `api_base`.
    """
    if not _serving.acquire(blocking=False):
        raise AlreadyServingError("a gateway is already serving in this process")
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    try:
        with _started(host, api_base, count_tokens, catalog or load_catalog()) as handle:
            yield handle
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        _serving.release()


@contextmanager
def _started(
    host: str, api_base: str | None, count_tokens: TokenCounter | None, catalog: PriceCatalog
) -> Iterator[Serving]:
    key = os.environ.get(PROVIDER_KEY_ENV)
    if not key:
        raise RuntimeError(f"{PROVIDER_KEY_ENV} is not set")
    if count_tokens is None:
        client = anthropic.AsyncAnthropic(api_key=key, base_url=api_base)
        count_tokens = provider_counter(client)
    with tempfile.TemporaryDirectory(prefix="relay-gateway-") as directory:
        path = Path(directory) / "config.yaml"
        path.write_text(yaml.safe_dump(render_config(catalog, api_base=api_base)))
        os.environ.update(
            CONFIG_FILE_PATH=str(path),
            LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY="true",
            LITELLM_TELEMETRY="False",
        )
        os.environ.pop("DATABASE_URL", None)
        ledger = MemoryLedger({})
        gateway = Gateway(catalog=catalog, ledger=ledger, count_tokens=count_tokens)
        configure(gateway)
        import litellm
        from litellm.proxy import proxy_server

        litellm.logging_callback_manager.remove_callback_from_all_lists(hooks)
        try:
            with run_app(proxy_server.app, host) as port:
                if not registered():
                    raise RuntimeError("the metering hook is not installed after startup")
                yield Serving(gateway=gateway, ledger=ledger, host=host, port=port)
        finally:
            litellm.logging_callback_manager.remove_callback_from_all_lists(hooks)
