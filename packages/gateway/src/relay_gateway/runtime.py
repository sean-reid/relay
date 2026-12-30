"""The gateway's process-wide state, shared by the proxy's auth handler and callbacks."""

import logging
from collections import Counter, defaultdict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from relay_domain.pricing import PriceCatalog
from relay_gateway.admission import Admitter
from relay_gateway.credentials import CredentialStore
from relay_gateway.ledger import Ledger, LedgerError, RequestState

REFUSED = "refused"
AWAY = "away"
ANSWERED = "answered"
BILLING = "billing"
DENIED = "denied"
LIMITED = "limited"
SPEND_CAP = "spend_cap"
SPEND_LIMIT = "spend_limit"
RATE_LIMIT_PREFIX = "anthropic-ratelimit-"
PROVIDER_PREFIX = "llm_provider-"
MAX_VALUE = 100
TokenCounter = Callable[[Mapping[str, Any], tuple[str, ...]], Awaitable[int]]


_log = logging.getLogger(__name__)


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
    settled_short: dict[str, bool] = field(default_factory=dict)
    provider_faults: dict[str, str] = field(default_factory=dict)
    last_outcomes: dict[str, str] = field(default_factory=dict)
    denials: dict[str, str] = field(default_factory=dict)
    limits: dict[str, tuple[str, str]] = field(default_factory=dict)
    served: set[str] = field(default_factory=set)
    token_times: dict[str, deque[tuple[datetime, int]]] = field(
        default_factory=lambda: defaultdict(deque)
    )
    token_peaks: dict[str, int] = field(default_factory=dict)
    rate_limits: dict[str, dict[str, str]] = field(default_factory=dict)
    rate_limit_waits: Counter[str] = field(default_factory=Counter)
    on_rate_limit: Callable[[], None] = lambda: None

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
        tokens = int(fields.get("input_tokens", 0)) + int(fields.get("output_tokens", 0))
        if event == "settled" and tokens:
            self._count_tokens(attempt, tokens)
        if event == "refused" and fields.get("reason") == "funds":
            short = bool(fields.get("settled_short", True))
            if attempt not in self.funds_refusals or (short and not self.settled_short[attempt]):
                self.funds_refusals[attempt] = str(fields["scope"])
                self.settled_short[attempt] = short

    def keep_rate_limits(self, attempt: str, headers: Mapping[str, Any]) -> None:
        """Keep the provider's rate-limit headers from the latest answer to an attempt, and no
        other header."""
        kept = {
            name.lower().removeprefix(PROVIDER_PREFIX): str(value)[:MAX_VALUE]
            for name, value in headers.items()
            if name.lower().removeprefix(PROVIDER_PREFIX).startswith(RATE_LIMIT_PREFIX)
        }
        if kept:
            self.rate_limits[attempt] = kept

    def rate_limited(self) -> None:
        """Tell the worker the provider rate-limited a request."""
        try:
            self.on_rate_limit()
        except Exception:
            _log.exception("the rate-limit hook failed")

    def rate_limit_waited(self, attempt: str) -> None:
        """Count one wait an attempt's request spent on the provider's rate limit."""
        self.rate_limit_waits[attempt] += 1

    def abandoned(self, attempt: str, request_id: str | None) -> None:
        """Settle at nothing a request whose client left while the relay waited out a rate limit:
        the provider answered it with a 429 and was sent nothing after."""
        if not request_id:
            return
        try:
            record = self.ledger.record(request_id)
            if attempt not in record.scopes:
                return
            self.ledger.settle(request_id, 0, f"provider-error:{request_id}")
        except LedgerError:
            return
        fields = {"settled": 0, "provider_error": "rate_limit_error"}
        if record.state is RequestState.SENT:
            self.record("settled", attempt, request_id, **fields)
        elif record.state is RequestState.UNKNOWN:
            self.audit.append(
                {"event": "settled", "attempt": attempt, "request_id": request_id} | fields
            )

    def _count_tokens(self, attempt: str, tokens: int) -> None:
        window = self.token_times[attempt]
        now = self.clock()
        window.append((now, tokens))
        while (now - window[0][0]).total_seconds() >= 60:
            window.popleft()
        held = sum(each for _, each in window)
        self.token_peaks[attempt] = max(self.token_peaks.get(attempt, 0), held)

    def peak_tokens_per_minute(self, attempt: str) -> int | None:
        """The most tokens, input and output, the provider settled for an attempt in any 60
        seconds; None when it settled none."""
        return self.token_peaks.get(attempt) or None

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
