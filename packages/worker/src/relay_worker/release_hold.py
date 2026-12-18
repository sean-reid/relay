"""Holding every run once the host's release parameter names a release other than the running one."""

import re
import sys
from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path

from relay_controller.holds import Hold
from relay_controller.notices import Notice, Notifier
from relay_domain.runs import RunRecord
from relay_worker.idle_exit import release_of
from relay_worker.images_registry import RELEASE_PARAMETER, aws

RELEASE_REASON = (
    "a new release is waiting, so the worker takes no new work, finishes its attempts and stops "
    "to install it; installing can wait for the release's images to build"
)
CHECK_EVERY = timedelta(minutes=5)
HOLD_FOR = timedelta(minutes=25)
READ_SECONDS = 15.0
REQUESTED_FILE = ".requested"
TAG_OR_COMMIT = r"[A-Za-z0-9][A-Za-z0-9._/-]*"

Read = Callable[[], str]


def read_release_parameter() -> str:
    """The value of /relay/host/release, through the instance role the update unit reads it with."""
    return aws(
        "ssm", "get-parameter", "--name", RELEASE_PARAMETER, "--query", "Parameter.Value",
        "--output", "text", seconds=READ_SECONDS,
    )  # fmt: skip


def running_releases(environ: Mapping[str, str], prefix: Path | None = None) -> frozenset[str]:
    """The names the running release goes by: its directory, and what the update unit last
    requested for it, which is a tag when the parameter holds one. Empty when that request is not
    on disk, as outside a host the update unit manages."""
    root = (Path(sys.prefix) if prefix is None else prefix).resolve().parent.parent
    try:
        requested = (root / REQUESTED_FILE).read_text("utf-8").strip()
    except (OSError, ValueError):
        return frozenset()
    if not re.fullmatch(TAG_OR_COMMIT, requested):
        return frozenset()
    return frozenset({requested, release_of(environ, prefix)})


class ReleaseHold:
    """Holds every run, for good, once the release parameter differs from `running`.

    The parameter is read at most every five minutes, and a read that fails is told once per
    error and leaves the worker working. A value that is not a tag or commit never counts. Once
    the hold begins the loop stops carrying, finishes the attempts in progress and exits idle,
    which is when the boot flow installs the release. The hold is renewed at each carry for
    longer than the idle exit's start margin, so held runs do not keep the loop awake. The owner
    hears once.
    """

    def __init__(
        self,
        notifier: Notifier,
        read: Read,
        running: Collection[str],
        say: Callable[[str], None],
    ) -> None:
        self._notifier = notifier
        self._read = read
        self._running = running
        self._say = say
        self._next: datetime | None = None
        self._failed = ""
        self._pending = False

    def _differs(self, now: datetime) -> bool:
        if self._next is not None and now < self._next:
            return False
        self._next = now + CHECK_EVERY
        try:
            value = self._read().strip()
        except Exception as error:
            if (kind := f"{type(error).__name__}: {error}") != self._failed:
                self._failed = kind
                self._say(f"loop: the release parameter could not be read, so work goes on: {kind}")
            return False
        self._failed = ""
        return bool(re.fullmatch(TAG_OR_COMMIT, value)) and value not in self._running

    def __call__(self, run: RunRecord, now: datetime) -> Hold | None:
        if not self._pending:
            if not self._differs(now):
                return None
            self._pending = True
            self._say(f"loop: {RELEASE_REASON}")
            try:
                self._notifier.notify(Notice(run.run_id, "", RELEASE_REASON, 1, now))
            except Exception as error:
                self._say(f"loop: the notice was not delivered ({type(error).__name__})")
        return Hold(RELEASE_REASON, now + HOLD_FOR)
