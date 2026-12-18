"""Holding every run while the provider cannot be reached or refuses the key."""

import os
import threading
from collections.abc import Callable
from datetime import datetime

import anthropic

from relay_controller.holds import Hold
from relay_controller.notices import Notice, Notifier
from relay_domain.catalog import load_catalog
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_gateway.proxy_config import PROVIDER_KEY_ENV
from relay_gateway.runtime import AWAY, DENIED, REFUSED, SPEND_CAP, SPEND_LIMIT
from relay_worker.hold_lock import synchronized
from relay_worker.loop_holds import FIRST_WAIT, LONGEST_WAIT

AWAY_REASON = "the provider is not answering, so runs wait until it does"
REFUSED_REASON = (
    "the provider rejected the key as revoked, expired or malformed, "
    "so runs wait until it is replaced"
)
DENIED_REASON = (
    "the provider denies the key access to its API, so runs wait until "
    "the organization's access or the key's permissions are fixed"
)
CAP_REASON = (
    "the account's monthly spend cap with the provider is reached, "
    "so runs wait until access resumes, which the provider's console shows"
)
LIMIT_REASON = (
    "the spend limit set in the provider's console is reached, "
    "so runs wait until it is raised or resets"
)
REASONS = {
    AWAY: AWAY_REASON,
    REFUSED: REFUSED_REASON,
    DENIED: DENIED_REASON,
    SPEND_CAP: CAP_REASON,
    SPEND_LIMIT: LIMIT_REASON,
}
PROBE_SECONDS = 5.0

Probe = Callable[[], str | None]


def provider_probe(api_base: str | None) -> Probe:
    """A probe that asks the provider to list one model, which is not billed and carries no
    completion. It goes to the base URL the gateway sends requests to, with the key the gateway
    reads, and does not retry. The whole probe, name lookup and reading the answer included,
    ends after five seconds, and one that runs out of time is `away`. It returns `refused` for a
    401, `denied` for a 403, which the model list gives only when the key itself has no access,
    `away` for no answer, a 429 or a 5xx, and None when the provider answers
    otherwise."""

    def ask() -> str | None:
        base = api_base or load_catalog().provider_endpoint
        client = anthropic.Anthropic(
            api_key=os.environ.get(PROVIDER_KEY_ENV, ""),
            base_url=base,
            timeout=PROBE_SECONDS,
            max_retries=0,
        )
        try:
            with client:
                client.models.list(limit=1)
        except anthropic.AuthenticationError:
            return REFUSED
        except anthropic.PermissionDeniedError:
            return DENIED
        except anthropic.APIConnectionError:
            return AWAY
        except anthropic.APIStatusError as error:
            return AWAY if error.status_code >= 500 or error.status_code == 429 else None
        return None

    def probe() -> str | None:
        found: list[str | None] = []
        worker = threading.Thread(target=lambda: found.append(ask()), daemon=True)
        worker.start()
        worker.join(PROBE_SECONDS)
        return found[0] if found else AWAY

    return probe


class ProviderHold:
    """Holds every run after an attempt ended because of the provider, until a probe succeeds.

    Nothing is sent while attempts work: the first probe follows an attempt that `failed`. A
    probe that fails is repeated after 15 seconds, then 30, doubling to five minutes; a refused
    or denied key waits five minutes each time, since waiting does not mend it. The owner hears
    once per cause. A 403 for one model's access holds nothing: the probe lists models, which that
    key can do, so the hold stays clear. A run in verifying is never held:
    its checks do not use the provider.
    """

    def __init__(self, notifier: Notifier, probe: Probe, say: Callable[[str], None]) -> None:
        self._notifier = notifier
        self._probe = probe
        self._say = say
        self._suspect = False
        self._lock = threading.RLock()
        self._until: datetime | None = None
        self._reason = AWAY_REASON
        self._failures = 0
        self._limit: str | None = None
        self._told: set[str] = set()

    @synchronized
    def failed(self) -> None:
        """An attempt ended because the provider was away, refused the key, or answered a 403."""
        self._suspect = True

    @synchronized
    def key_denied(self, run_id: str, now: datetime) -> bool:
        """Whether the key itself is refused or denied, after an attempt ended in a 403 for one
        model. A hold in force already knows, so nothing is asked; otherwise the provider is
        asked once, and the answer is the hold's own, so the next carry asks nothing."""
        if self._until is not None and now < self._until:
            return self._reason in (REFUSED_REASON, DENIED_REASON)
        fault = self._ask(run_id, now)
        return fault in (REFUSED, DENIED)

    @synchronized
    def limited(self, kind: str) -> None:
        """An attempt ended because the provider said a spend limit is reached. The probe cannot
        see a limit, so the hold lasts five minutes and the next attempt asks again."""
        self._limit = kind

    @synchronized
    def served(self) -> None:
        """The provider completed a request, so a spend limit reached after this is a new
        episode and its notice is told again."""
        self._told -= {CAP_REASON, LIMIT_REASON}

    @synchronized
    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if run.state is RunState.VERIFYING:
            return None
        if self._until is not None and now < self._until:
            self._limit = None
            return Hold(self._reason, self._until)
        if self._limit is not None:
            self._reason, self._until, self._limit = REASONS[self._limit], now + LONGEST_WAIT, None
            self._announce(run.run_id, now)
            return Hold(self._reason, self._until)
        if not self._suspect:
            return None
        if self._ask(run.run_id, now) is None:
            return None
        return Hold(self._reason, self._until) if self._until is not None else None

    @synchronized
    def _ask(self, run_id: str, now: datetime) -> str | None:
        """Probe the provider. A clean answer uses up the suspicion and ends any hold; a fault
        holds. Returns the fault, or None."""
        fault = self._probe()
        if fault is None:
            if self._failures:
                self._say("loop: the provider answers again")
            self._suspect, self._until, self._failures = False, None, 0
            self._told &= {CAP_REASON, LIMIT_REASON}
            return None
        self._suspect = True
        self._failures += 1
        wait = (
            LONGEST_WAIT
            if fault in (REFUSED, DENIED)
            else FIRST_WAIT * (1 << min(self._failures - 1, 16))
        )
        self._reason = REASONS[fault]
        self._until = now + min(wait, LONGEST_WAIT)
        self._announce(run_id, now)
        return fault

    def _announce(self, run_id: str, now: datetime) -> None:
        if self._reason in self._told:
            return
        self._told.add(self._reason)
        self._say(f"loop: {self._reason}")
        try:
            self._notifier.notify(Notice(run_id, "", self._reason, 1, now))
        except Exception as error:
            self._say(f"loop: the notice was not delivered ({type(error).__name__})")
