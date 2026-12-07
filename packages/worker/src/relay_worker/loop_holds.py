"""Holds the worker's loop puts on a run before the controller's loop carries it."""

from collections.abc import Callable
from datetime import datetime, timedelta

from relay_controller.holds import Hold
from relay_controller.notices import Notice, Notifier
from relay_domain.runs import RunRecord

BeforeCarry = Callable[[RunRecord, datetime], Hold | None]

DOCKER_REASON = "Docker is not reachable, so runs wait until it is"
FIRST_WAIT = timedelta(seconds=15)
LONGEST_WAIT = timedelta(minutes=5)
RECHECK = timedelta(seconds=10)


def first_hold(*hooks: BeforeCarry) -> BeforeCarry:
    """One hook that returns the first hold in force among `hooks`, asked in order."""

    def hook(run: RunRecord, now: datetime) -> Hold | None:
        for ask in hooks:
            hold = ask(run, now)
            if hold is not None and hold.until > now:
                return hold
        return None

    return hook


class DockerHold:
    """Holds every run while the Docker daemon does not answer.

    A daemon that does not answer is asked again after 15 seconds, then 30, doubling to five
    minutes, and the owner hears once when the wait begins. One that answers is asked again at
    most every ten seconds. While it answers, `ready` runs for each run asked about, and an
    error from it is that run's step failing.
    """

    def __init__(
        self,
        notifier: Notifier,
        probe: Callable[[], bool],
        ready: Callable[[RunRecord], None],
        say: Callable[[str], None],
    ) -> None:
        self._notifier = notifier
        self._probe = probe
        self._ready = ready
        self._say = say
        self._until: datetime | None = None
        self._failures = 0
        self._answered: datetime | None = None

    def failed(self) -> None:
        """An attempt ended in a Docker error: the daemon is asked at the next carry."""
        self._answered = None

    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if self._until is not None and now < self._until:
            return Hold(DOCKER_REASON, self._until)
        if self._answered is None or now - self._answered >= RECHECK or self._until is not None:
            if not self._probe():
                return self._away(run, now)
            if self._failures:
                self._say("loop: Docker answers again")
            self._until, self._failures, self._answered = None, 0, now
        self._ready(run)
        return None

    def _away(self, run: RunRecord, now: datetime) -> Hold:
        self._failures += 1
        self._answered = None
        wait = min(FIRST_WAIT * (1 << min(self._failures - 1, 16)), LONGEST_WAIT)
        self._until = now + wait
        if self._failures == 1:
            self._say(f"loop: {DOCKER_REASON}")
            try:
                self._notifier.notify(Notice(run.run_id, "", DOCKER_REASON, 1, now))
            except Exception as error:
                self._say(f"loop: the notice was not delivered ({type(error).__name__})")
        return Hold(DOCKER_REASON, self._until)
