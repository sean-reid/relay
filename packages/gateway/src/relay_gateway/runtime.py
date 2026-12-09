"""The gateway's process-wide state, shared by the proxy's auth handler and callbacks."""

from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from relay_domain.pricing import PriceCatalog
from relay_gateway.admission import Admitter
from relay_gateway.credentials import CredentialStore
from relay_gateway.ledger import Ledger

REFUSED = "refused"
AWAY = "away"
ANSWERED = "answered"
BILLING = "billing"
DENIED = "denied"
LIMITED = "limited"
SPEND_CAP = "spend_cap"
SPEND_LIMIT = "spend_limit"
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
    tally: dict[str, Counter[str]] = field(default_factory=lambda: defaultdict(Counter))
    funds_refusals: dict[str, str] = field(default_factory=dict)
    provider_faults: dict[str, str] = field(default_factory=dict)
    last_outcomes: dict[str, str] = field(default_factory=dict)
    denials: dict[str, str] = field(default_factory=dict)
    limits: dict[str, tuple[str, str]] = field(default_factory=dict)
    served: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.admitter = Admitter(self.ledger, self.catalog)

    def record(
        self, event: str, attempt: str, request_id: str | None = None, **fields: Any
    ) -> None:
        """Append to the audit trail and keep per-attempt counts and the first funds refusal.

        The counts and the refusal outlive the bounded trail, so no attempt can push another's
        record out of it.
        """
        entry = {"event": event, "attempt": attempt} | fields
        if request_id is not None:
            entry["request_id"] = request_id
        self.audit.append(entry)
        counts = self.tally[attempt]
        counts[event] += 1
        counts["input_tokens"] += int(fields.get("input_tokens", 0))
        counts["output_tokens"] += int(fields.get("output_tokens", 0))
        if event == "refused" and fields.get("reason") == "funds":
            self.funds_refusals.setdefault(attempt, str(fields["scope"]))

    def fault(self, attempt: str, kind: str) -> None:
        """Keep the worst provider fault an attempt met: a refused key outranks an absent provider."""
        if kind == REFUSED or attempt not in self.provider_faults:
            self.provider_faults[attempt] = kind
        self.last_outcomes[attempt] = kind

    def answered(self, attempt: str) -> None:
        """Keep that the provider's latest answer to an attempt was no fault: a success or an
        error that is the request's own."""
        self.last_outcomes[attempt] = ANSWERED

    def completed(self, attempt: str) -> None:
        """Keep that the provider completed a request of an attempt, as a message or a stream."""
        self.served.add(attempt)
        self.answered(attempt)

    def billing(self, attempt: str) -> None:
        """Keep that the provider's latest answer to an attempt said the account's credit balance
        is too low."""
        self.last_outcomes[attempt] = BILLING

    def limited(self, attempt: str, kind: str, said: str) -> None:
        """Keep that the provider's latest answer to an attempt said a spend limit is reached:
        `kind` is the account's monthly cap or a limit its owner set, `said` the provider's words."""
        self.limits[attempt] = (kind, said)
        self.last_outcomes[attempt] = LIMITED

    def denied(self, attempt: str, reason: str) -> None:
        """Keep that the provider's latest answer to an attempt was a 403: the key has no access to
        what the request named. It says nothing about the key's other requests."""
        self.denials[attempt] = reason
        self.last_outcomes[attempt] = DENIED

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
