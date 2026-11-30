"""What was sent to the owner's phone, and the contract both stores keep."""

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from relay_domain.outbox import KEY_PATTERN, Delivery, Outcome


@dataclass(frozen=True)
class Recorded:
    """The delivery as stored after a call, and whether the call changed it."""

    delivery: Delivery
    changed: bool


class OutboxRecords(Protocol):
    """One delivery per message key, stored compare-and-set on its `version`.

    `record` applies `decide`: a sent delivery is final, a failed one counts the try, and a
    failure more than a day after the first try gives up for good. A repeat of what is stored
    changes nothing and returns it. A key that is not a prefix and ids raises `ValueError`.

    `known` returns the deliveries that exist for a batch of keys, however many. `cutover` is
    when a notifier first started on this store, or None before that; `set_cutover` stores `at`
    if nothing is stored and returns whatever is stored, so the first call wins a race.

    A stored record that does not load, or is stored under a name that is not its own, raises
    `DamagedOutboxError` from every call that reads it, and is never overwritten.
    """

    def get(self, key: str) -> Delivery | None: ...

    def known(self, keys: Collection[str]) -> dict[str, Delivery]: ...

    def record(self, key: str, kind: str, outcome: Outcome, at: datetime) -> Delivery: ...

    def cutover(self) -> datetime | None: ...

    def set_cutover(self, at: datetime) -> datetime: ...


def require_key(key: str) -> str:
    if re.fullmatch(KEY_PATTERN, key) is None or len(key) > 300:
        raise ValueError("a key is a prefix and ids")
    return key
