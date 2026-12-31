"""The chance each task of a prepared handoff has of an accepted result, asked of the
classification service before anything is submitted.

The route answers only when RELAY_PASS_CHANCE is set. Each ask that reaches the service is paid
for, so it is bounded three ways: an answer is kept per handoff and brief, a failed ask is kept
for `FAILED_SECONDS`, identical asks at once in one instance share one call, and each owner has
`RELAY_PASS_CHANCE_DAILY_LIMIT` uncached asks a UTC day, counted in the store.
"""

import hashlib
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import Field

from relay_api.advice import ASK_SECONDS, Advisor
from relay_api.errors import ApiError
from relay_api.timing import to_stdout
from relay_domain.advice import AdviceRecord, NoAdvice, PassChanceReply
from relay_domain.base import Contract
from relay_domain.estimate import ASK_BRIEF_CHARS
from relay_domain.hashing import manifest_hash
from relay_domain.manifest import RunManifest
from relay_routing.wording import WORDING_VERSION
from relay_store.budget import remaining
from relay_store.errors import StoreError
from relay_store.records import Records

FLAG = "RELAY_PASS_CHANCE"
LIMIT = "RELAY_PASS_CHANCE_DAILY_LIMIT"
DAILY_LIMIT = 50
KEPT = 128
VIEWS_KEPT = 512
FAILED_SECONDS = 60
NO_RUN = "00000000-0000-0000-0000-000000000000"

type Clock = Callable[[], datetime]


class PassChanceRequest(Contract):
    manifest: RunManifest
    brief: str = Field(max_length=ASK_BRIEF_CHARS)


@dataclass(frozen=True)
class Kept:
    reply: PassChanceReply
    until: datetime | None


def _now() -> datetime:
    return datetime.now(UTC)


def _midnight(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=UTC)


class PassChance:
    def __init__(
        self,
        advisor: Advisor,
        daily_limit: int = DAILY_LIMIT,
        kept: int = KEPT,
        clock: Clock = _now,
        log: Callable[[str], None] = to_stdout,
    ) -> None:
        self._advisor = advisor
        self._daily = daily_limit
        self._limit = kept
        self._clock = clock
        self._log = log
        self._kept: OrderedDict[str, Kept] = OrderedDict()
        self._flights: dict[str, threading.Event] = {}
        self._views: OrderedDict[tuple[str, str], dict[str, Any] | None] = OrderedDict()
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        return "PassChance()"

    def reply(
        self, manifest: RunManifest, brief: str, owner: str, records: Records
    ) -> PassChanceReply:
        """The answer for the handoff and brief. A repeat is served from memory, and so is an ask
        that failed in the last minute. Raises ApiError 429 when the owner has used the day's
        asks."""
        digest = manifest_hash(manifest)
        key = f"{digest}:{hashlib.sha256(brief.encode()).hexdigest()}"
        while True:
            with self._lock:
                found = self._kept_reply(key)
                if found is not None:
                    return found.model_copy(update={"cached": True})
                flight = self._flights.get(key)
                if flight is None:
                    self._flights[key] = threading.Event()
                    break
            flight.wait(ASK_SECONDS + 1)
        try:
            return self._fresh(key, digest, manifest, brief, owner, records)
        finally:
            with self._lock:
                self._flights.pop(key).set()

    def view(self, key: tuple[str, str]) -> tuple[bool, dict[str, Any] | None]:
        """Whether a run's estimate view is remembered, and what it is. A run's inputs never
        change, so what was read for a run and its input revision holds."""
        with self._lock:
            if key not in self._views:
                return False, None
            self._views.move_to_end(key)
            return True, self._views[key]

    def remember_view(self, key: tuple[str, str], shown: dict[str, Any] | None) -> None:
        with self._lock:
            self._views[key] = shown
            while len(self._views) > VIEWS_KEPT:
                self._views.popitem(last=False)

    def _kept_reply(self, key: str) -> PassChanceReply | None:
        found = self._kept.get(key)
        if found is None:
            return None
        if found.until is not None and self._clock() >= found.until:
            del self._kept[key]
            return None
        self._kept.move_to_end(key)
        return found.reply

    def _keep(self, key: str, reply: PassChanceReply, until: datetime | None) -> None:
        with self._lock:
            self._kept[key] = Kept(reply, until)
            while len(self._kept) > self._limit:
                self._kept.popitem(last=False)

    def _fresh(
        self,
        key: str,
        digest: str,
        manifest: RunManifest,
        brief: str,
        owner: str,
        records: Records,
    ) -> PassChanceReply:
        repository = manifest.source.repository
        if self._advisor.refusal(repository) is not None:
            return PassChanceReply.of(self._ask(manifest, brief))
        left = remaining()
        if left is not None and left < ASK_SECONDS:
            return PassChanceReply.of(_none(NoAdvice.DEADLINE))
        now = self._clock()
        day = now.date().isoformat()
        calls = records.take_ask(owner, day, self._daily)
        if calls is None:
            reset = _midnight(now)
            raise ApiError(
                429,
                "ask_limit",
                f"This owner has used the {self._daily} pass-chance asks a day. "
                f"The count resets at {reset.isoformat()}.",
                headers={"Retry-After": str(max(1, int((reset - now).total_seconds())))},
            )
        record = self._ask(manifest, brief)
        reply = PassChanceReply.of(record)
        cost = record.usage.cost_nanos if record.usage else 0
        if cost:
            try:
                records.add_ask_cost(owner, day, cost)
            except StoreError:
                cost = -1
        self._log(
            json.dumps(
                {
                    "msg": "pass_chance_ask",
                    "principal": owner,
                    "manifest": digest,
                    "cost_nanos": cost,
                    "calls_today": calls,
                    "reason": None if record.reason is None else record.reason.value,
                }
            )
        )
        failed = record.reason is not None
        self._keep(
            key, reply, self._clock() + timedelta(seconds=FAILED_SECONDS) if failed else None
        )
        return reply

    def _ask(self, manifest: RunManifest, brief: str) -> AdviceRecord:
        return self._advisor.advise(
            NO_RUN, manifest.source.repository, lambda: (manifest, brief.encode())
        )


def _none(reason: NoAdvice) -> AdviceRecord:
    return AdviceRecord(
        schema_version="1.0",
        run_id=NO_RUN,
        asked_at=datetime.now(UTC),
        wording_version=WORDING_VERSION,
        reason=reason,
    )


def make_pass_chance(environ: Mapping[str, str], advisor: Advisor) -> PassChance | None:
    """The route's state when RELAY_PASS_CHANCE is 1 or true, else None, and the route refuses.
    The daily limit is RELAY_PASS_CHANCE_DAILY_LIMIT, 50 when unset or not a whole number."""
    if environ.get(FLAG, "").strip().lower() not in ("1", "true"):
        return None
    raw = environ.get(LIMIT, "").strip()
    return PassChance(advisor, int(raw) if raw.isdigit() else DAILY_LIMIT)
