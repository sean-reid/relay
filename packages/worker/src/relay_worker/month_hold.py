"""Holding every run while the month's model spending limit is reached."""

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from relay_controller.held import MONTH_ACTOR
from relay_controller.holds import Hold
from relay_controller.loop_state import write_atomically
from relay_controller.notices import Notice, Notifier
from relay_domain.control import StoreControl
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import RequestTooLargeError, reservation_nanos
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError
from relay_worker.models import Route

__all__ = ["MONTH_ACTOR", "MonthHold", "held_for_month", "least_request", "month_reason"]

HOLD_FILE = "month-hold.json"


def month_reason(month: str) -> str:
    return f"the model spending limit for {month} is reached, so runs wait for the next month"


def held_for_month(control: StoreControl) -> str | None:
    """The month a store control says the loop is holding runs for, or None.

    The hold is the store's pause set by the month-limit actor, and it is set in the month it
    is for, so the month is the UTC month of `changed_at`.
    """
    if control.paused and control.changed_by == MONTH_ACTOR:
        return control.changed_at.astimezone(UTC).strftime("%Y-%m")
    return None


def least_request(routes: Mapping[str, Route]) -> int:
    """The nanodollars the gateway reserves for the smallest request any route can make: no
    prompt, and the route's whole output ceiling. A month with less left than this admits nothing."""
    catalog = load_catalog()
    found = []
    for route in routes.values():
        try:
            found.append(reservation_nanos(0, route.max_output_tokens, catalog.price(route.model)))
        except RequestTooLargeError:
            continue
    return min(found, default=0)


def _next_month(now: datetime) -> datetime:
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=UTC)


class MonthHold:
    """Holds every run, through the store's own pause, when the month cannot fund a request.

    `spent` says what the ledger counts as spent in a month, settled plus held. The month is
    closed when its limit less that is under `least`, after an attempt's request was refused
    for the month's funds, or when the record of an earlier hold names this month and a limit
    not under this one. The loop pauses the store as the month-limit actor and writes the
    month and the limit in force beside the store's loop state, so a restart remembers what set
    the hold. The owner hears once per month. The loop resumes the store only while that actor
    is the one who paused it and the month is not closed, which a new month or a larger limit
    than the recorded one brings about; a record that is missing or unreadable leaves the room
    alone to decide. It keeps trying while a release fails. A pause by the owner is never lifted.
    Runs in verifying are not held: their checks use no model.
    """

    def __init__(
        self,
        control: ControlRecords,
        notifier: Notifier,
        notices: Path,
        limit_nanos: int,
        least: int,
        spent: Callable[[str], int],
        say: Callable[[str], None],
    ) -> None:
        self._control = control
        self._notifier = notifier
        self._notices = notices
        self._record = notices.parent / HOLD_FILE
        self._limit = limit_nanos
        self._least = least
        self._spent = spent
        self._say = say
        self._refused: str | None = None
        self._seen: str | None = None
        self._pending = False
        self._told: set[str] = set()

    def refused(self, month: str) -> None:
        """An attempt's request was refused for `month`'s funds, whatever the arithmetic says."""
        self._refused = month

    def closed(self, now: datetime) -> bool:
        month = now.strftime("%Y-%m")
        if self._refused == month or self._limit - self._spent(month) < self._least:
            return True
        recorded = self._recorded()
        return recorded is not None and recorded[0] == month and self._limit <= recorded[1]

    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if run.state is RunState.VERIFYING or not self.closed(now):
            return None
        month = now.strftime("%Y-%m")
        decided = self._control.set_store(True, MONTH_ACTOR, now)
        self._remember(month)
        if decided.changed:
            self._say(f"loop: {month_reason(month)}")
        self._announce(run.run_id, month, now)
        return Hold(month_reason(month), _next_month(now))

    def start(self, now: datetime) -> None:
        """Resume a store this hold paused when it may: a restart with a larger limit does."""
        self._seen = now.strftime("%Y-%m")
        self._pending = not self._release(now)

    def tick(self, now: datetime) -> None:
        """Between cycles: look at the store again when the month has turned, and while an
        earlier release failed."""
        month = now.strftime("%Y-%m")
        if month != self._seen or self._pending:
            self._pending = not self._release(now)
            if not self._pending:
                self._seen = month

    def _release(self, now: datetime) -> bool:
        try:
            current = self._control.store_control()
            if held_for_month(current) is None or self.closed(now):
                return True
            if self._control.set_store(False, MONTH_ACTOR, now).changed:
                self._say("loop: the month has room again, so runs go on")
        except DamagedControlError:
            return False
        except Exception as error:
            self._say(f"loop: the month's hold was not lifted ({type(error).__name__})")
            return False
        return True

    def _remember(self, month: str) -> None:
        if self._recorded() == (month, self._limit):
            return
        try:
            text = json.dumps({"month": month, "limit_nanos": self._limit})
            write_atomically(self._record, text + "\n")
        except OSError as error:
            self._say(f"loop: the month's hold was not recorded ({type(error).__name__})")

    def _recorded(self) -> tuple[str, int] | None:
        try:
            found = json.loads(self._record.read_text(encoding="utf-8"))
            month, limit = found["month"], found["limit_nanos"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        if not isinstance(month, str) or not isinstance(limit, int):
            return None
        return month, limit

    def _announce(self, run_id: str, month: str, now: datetime) -> None:
        if month in self._told:
            return
        reason = month_reason(month)
        if not self._announced(reason):
            try:
                self._notifier.notify(Notice(run_id, "", reason, 1, now))
            except Exception as error:
                self._say(f"loop: the notice was not delivered ({type(error).__name__})")
        if self._announced(reason):
            self._told.add(month)

    def _announced(self, reason: str) -> bool:
        try:
            lines = self._notices.read_text(encoding="utf-8").splitlines()
        except OSError:
            return False
        for line in lines:
            try:
                if json.loads(line).get("reason") == reason:
                    return True
            except ValueError:
                continue
        return False
