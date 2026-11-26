"""The gateway's process-wide state, shared by the proxy's auth handler and callbacks."""

from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from relay_gateway.admission import Admitter
from relay_gateway.credentials import CredentialStore
from relay_gateway.ledger import Ledger
from relay_gateway.pricing import PriceCatalog

TokenCounter = Callable[[Mapping[str, Any], tuple[str, ...]], Awaitable[int]]


@dataclass
class Gateway:
    catalog: PriceCatalog
    ledger: Ledger
    count_tokens: TokenCounter
    credentials: CredentialStore = field(default_factory=CredentialStore)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    admitter: Admitter = field(init=False)
    audit: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=10_000))

    def __post_init__(self) -> None:
        self.admitter = Admitter(self.ledger, self.catalog)

    def revoke(self, attempt_scope: str) -> None:
        """Cancel or fence an attempt: no new admissions and no valid credential."""
        self.admitter.revoke(attempt_scope)
        self.credentials.revoke(attempt_scope)


_current: Gateway | None = None


def configure(gateway: Gateway) -> None:
    global _current
    _current = gateway


def current() -> Gateway:
    if _current is None:
        raise RuntimeError("the gateway is not configured; the proxy must not serve requests")
    return _current
