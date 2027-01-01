"""Start the gateway inside the calling process and hand out attempt credentials."""

import logging
import os
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal, NamedTuple

import anthropic
import uvicorn
import yaml
from pydantic import Field

from relay_domain.base import Contract
from relay_domain.catalog import load_catalog
from relay_domain.pricing import PriceCatalog
from relay_gateway.admission import AttemptBinding
from relay_gateway.journal import Journal, JournaledLedger
from relay_gateway.ledger import MemoryLedger
from relay_gateway.provider_count import provider_counter
from relay_gateway.provider_relay import relay_app
from relay_gateway.proxy_config import PROVIDER_KEY_ENV, render_config
from relay_gateway.proxy_hooks import hooks, registered
from relay_gateway.runtime import Gateway, TokenCounter, configure
from relay_gateway.startup_log import expected_startup_silenced

_START_SECONDS = 30
_STOP_SECONDS = 10
_GRACE_SECONDS = 5
_log = logging.getLogger(__name__)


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
    settled_short: bool = True


class Spent(Contract):
    """What the ledger and audit trail hold for one attempt."""

    nanos: int
    held: int
    requests: int
    refused: int
    unresolved: int
    input_tokens: int
    output_tokens: int
    tokens_per_minute: int | None = None
    rate_limits: dict[str, str] = Field(default_factory=dict)
    rate_limit_waits: int = 0


class Progress(NamedTuple):
    """An attempt's admitted requests, its settled nanodollars, and whether one is in flight."""

    requests: int
    nanos: int
    calling: bool


@dataclass(frozen=True)
class Serving:
    gateway: Gateway
    ledger: MemoryLedger
    host: str
    port: int
    journal: Journal | None = None
    alive: Callable[[], bool] = field(default=lambda: True)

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

    def seed(self, scope: str, spent: int) -> None:
        """Count nanodollars a scope spent before this gateway started, before it admits anything."""
        self.ledger.seed(scope, spent)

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
        counts = self.gateway.tally[scope]
        return counts["admitted"] - counts["settled"] - counts["unknown"]

    def funds_refusal(self, binding: AttemptBinding) -> FundsRefusal | None:
        """Read from the gateway's own record, never from anything the sandbox wrote."""
        scope = self.gateway.funds_refusals.get(binding.attempt_scope)
        if scope is None:
            return None
        return FundsRefusal(
            scope=scope,
            limit=self.ledger.allowance(scope).limit,
            settled_short=self.gateway.settled_short.get(binding.attempt_scope, True),
        )

    def provider_fault(self, attempt_scope: str) -> str | None:
        """The worst fault the provider caused the attempt, from the gateway's record: `refused`
        for a 401 or 403, `away` for no answer, a 429 or a 5xx, None for neither."""
        return self.gateway.provider_faults.get(attempt_scope)

    def provider_served(self, attempt_scope: str) -> bool:
        """Whether the provider completed any request of the attempt."""
        return attempt_scope in self.gateway.served

    def provider_limit(self, attempt_scope: str) -> tuple[str, str] | None:
        """The spend limit the provider said the attempt reached, as its kind and the provider's
        words, or None when it did not."""
        return self.gateway.limits.get(attempt_scope)

    def provider_denial(self, attempt_scope: str) -> str | None:
        """What the provider said when it denied the attempt's key access to the model the attempt
        named, or None when it did not."""
        return self.gateway.denials.get(attempt_scope)

    def provider_outcome(self, attempt_scope: str) -> str | None:
        """What the provider's latest answer to the attempt was: `away` or `refused` when it was
        a fault, `denied` for a 403, `limited` for a spend limit, `billing` when it said the balance is too low, `answered` when it was neither, None
        when the attempt got none."""
        return self.gateway.last_outcomes.get(attempt_scope)

    def progress(self, binding: AttemptBinding) -> Progress:
        """The books an attempt still running can be read for from another thread."""
        scope = binding.attempt_scope
        counts = self.gateway.tally.get(scope)
        return Progress(
            requests=0 if counts is None else counts["admitted"],
            nanos=self.ledger.allowance(scope).settled,
            calling=bool(self.ledger.in_flight(scope)),
        )

    def spent(self, binding: AttemptBinding) -> Spent:
        scope = binding.attempt_scope
        allowance = self.ledger.allowance(scope)
        counts = self.gateway.tally[scope]
        return Spent(
            nanos=allowance.settled,
            held=allowance.reserved,
            requests=counts["admitted"],
            refused=counts["refused"],
            unresolved=len(self.ledger.unresolved(scope)),
            input_tokens=counts["input_tokens"],
            output_tokens=counts["output_tokens"],
            tokens_per_minute=self.gateway.peak_tokens_per_minute(scope),
            rate_limits=dict(self.gateway.rate_limits.get(scope, {})),
            rate_limit_waits=self.gateway.rate_limit_waits[scope],
        )


def free_port(host: str = "127.0.0.1") -> int:
    with socket.socket() as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


@contextmanager
def _running(
    app: Any, host: str, lifespan: Literal["auto", "on", "off"]
) -> Iterator[tuple[int, threading.Thread]]:
    port = free_port(host)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="error",
            lifespan=lifespan,
            timeout_graceful_shutdown=_GRACE_SECONDS,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + _START_SECONDS
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError(f"the server on {host}:{port} did not start")
            time.sleep(0.02)
        yield port, thread
    finally:
        server.should_exit = True
        # A thread still in its event loop when the interpreter ends takes the process with it.
        thread.join(timeout=_STOP_SECONDS)
        if thread.is_alive():
            _log.warning("the server on %s:%s did not stop", host, port)


@contextmanager
def run_app(
    app: Any, host: str = "127.0.0.1", lifespan: Literal["auto", "on", "off"] = "auto"
) -> Iterator[int]:
    """Serve an ASGI app on a free port in a thread, and stop it on exit."""
    with _running(app, host, lifespan) as (port, _):
        yield port


@contextmanager
def serving(
    *,
    host: str = "127.0.0.1",
    api_base: str | None = None,
    count_tokens: TokenCounter | None = None,
    catalog: PriceCatalog | None = None,
    journal: Journal | None = None,
    on_rate_limit: Callable[[], None] | None = None,
) -> Iterator[Serving]:
    """Run the metering proxy in this process on a free port.

    The provider key is read from `RELAY_PROVIDER_API_KEY` here and by the proxy, never passed on.
    Without `count_tokens`, prompt tokens are counted by the provider at `api_base`. With a
    `journal`, every request is appended to it before it is sent; without one, the ledger
    lives in memory only. `on_rate_limit` is called, from the gateway's threads, once for each
    request the provider rate-limits.
    """
    if not _serving.acquire(blocking=False):
        raise AlreadyServingError("a gateway is already serving in this process")
    saved = {key: os.environ.get(key) for key in _ENV_KEYS}
    try:
        with (
            expected_startup_silenced(),
            _started(
                host, api_base, count_tokens, catalog or load_catalog(), journal, on_rate_limit
            ) as handle,
        ):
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
    host: str,
    api_base: str | None,
    count_tokens: TokenCounter | None,
    catalog: PriceCatalog,
    journal: Journal | None,
    on_rate_limit: Callable[[], None] | None,
) -> Iterator[Serving]:
    key = os.environ.get(PROVIDER_KEY_ENV)
    if not key:
        raise RuntimeError(f"{PROVIDER_KEY_ENV} is not set")
    if count_tokens is None:
        client = anthropic.AsyncAnthropic(api_key=key, base_url=api_base)
        count_tokens = provider_counter(client)
    with tempfile.TemporaryDirectory(prefix="relay-gateway-") as directory, ExitStack() as stack:
        path = Path(directory) / "config.yaml"
        relayed, relay_thread = stack.enter_context(
            _running(relay_app(api_base or catalog.provider_endpoint), "127.0.0.1", "auto")
        )
        path.write_text(
            yaml.safe_dump(render_config(catalog, api_base=f"http://127.0.0.1:{relayed}"))
        )
        os.environ.update(
            CONFIG_FILE_PATH=str(path),
            LITELLM_DANGEROUSLY_PERMIT_WEAK_OR_UNSET_MASTER_KEY="true",
            LITELLM_TELEMETRY="False",
        )
        os.environ.pop("DATABASE_URL", None)
        ledger = MemoryLedger({}) if journal is None else JournaledLedger({}, journal)
        gateway = Gateway(catalog=catalog, ledger=ledger, count_tokens=count_tokens)
        if on_rate_limit is not None:
            gateway.on_rate_limit = on_rate_limit
        configure(gateway)
        import litellm
        from litellm.proxy import proxy_server

        litellm.logging_callback_manager.remove_callback_from_all_lists(hooks)
        try:
            with _running(proxy_server.app, host, "auto") as (port, thread):
                if not registered():
                    raise RuntimeError("the metering hook is not installed after startup")
                yield Serving(
                    gateway,
                    ledger,
                    host,
                    port,
                    journal,
                    lambda: thread.is_alive() and relay_thread.is_alive(),
                )
        finally:
            litellm.logging_callback_manager.remove_callback_from_all_lists(hooks)
