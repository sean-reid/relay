"""Holding every run while the month's model spending limit is reached."""

import json
import threading
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from relay_controller.held import MONTH_ACTOR, held_for_month
from relay_controller.holds import Hold
from relay_controller.loop_state import write_atomically
from relay_controller.notices import Notice, Notifier
from relay_domain.catalog import load_catalog
from relay_domain.cost import RequestTooLargeError
from relay_domain.funding import route_reservation
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_domain.work import month_end
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError
from relay_worker.hold_lock import synchronized
from relay_worker.models import Route

__all__ = ["MONTH_ACTOR", "MonthHold", "held_for_month", "least_request", "month_reason"]

HOLD_FILE = "month-hold.json"
SHARED_WAIT = timedelta(seconds=60)
SHARED_REASON = (
    "attempts running beside this one held part of the model spending limit, so this run "
    "waits before it asks again"
)


def month_reason(month: str) -> str:
    return f"the model spending limit for {month} is reached, so runs wait for the next month"


def least_request(routes: Mapping[str, Route]) -> int:
    """The nanodollars the gateway reserves for the smallest request any route can make: no
    prompt, and the route's whole output ceiling. A month with less left than this admits nothing."""
    catalog = load_catalog()
    found = []
    for route in routes.values():
        try:
            found.append(route_reservation(route, catalog))
        except RequestTooLargeError:
            continue
    return min(found, default=0)


class MonthHold:
    """Holds every run, through the store's own pause, when the month cannot fund a request.

    `spent` says what the ledger counts as settled in a month, not what running attempts hold. The month is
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
        self._lock = threading.RLock()
        self._soft: dict[str, datetime | None] = {}
        self._say = say
        self._refused: str | None = None
        self._seen: str | None = None
        self._pending = False
        self._told: set[str] = set()

    @synchronized
    def refused(self, month: str) -> None:
        """An attempt's request was refused for `month`'s funds, whatever the arithmetic says.
        Only a refusal the settled spend explains is told here."""
        self._refused = month

    @synchronized
    def soft_refused(self, run_id: str) -> None:
        """An attempt of the run was refused only for funds that attempts beside it held: the
        run waits `SHARED_WAIT` before it is tried again."""
        self._soft[run_id] = None

    @synchronized
    def closed(self, now: datetime) -> bool:
        month = now.strftime("%Y-%m")
        if self._refused == month or self._limit - self._spent(month) < self._least:
            return True
        recorded = self._recorded()
        return recorded is not None and recorded[0] == month and self._limit <= recorded[1]

    @synchronized
    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if run.state is RunState.VERIFYING:
            return None
        if not self.closed(now):
            return self._softly(run.run_id, now)
        month = now.strftime("%Y-%m")
        decided = self._control.set_store(True, MONTH_ACTOR, now)
        self._remember(month)
        if decided.changed:
            self._say(f"loop: {month_reason(month)}")
        self._announce(run.run_id, month, now)
        return Hold(month_reason(month), month_end(now))

    def _softly(self, run_id: str, now: datetime) -> Hold | None:
        if run_id not in self._soft:
            return None
        until = self._soft[run_id]
        if until is None:
            until = self._soft[run_id] = now + SHARED_WAIT
        if now >= until:
            del self._soft[run_id]
            return None
        return Hold(SHARED_REASON, until)

    @synchronized
    def start(self, now: datetime) -> None:
        """Resume a store this hold paused when it may: a restart with a larger limit does."""
        self._seen = now.strftime("%Y-%m")
        self._pending = not self._release(now)

    @synchronized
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
            if self._control.set_store(False, MONTH_ACTOR, now, if_version=current.version).changed:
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
