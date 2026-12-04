"""Sending what is due: two a cycle, capped, backed off after a failure, and recorded.

A crash, or a process that ends before a send's record succeeds, repeats that one message.
"""

from collections import deque
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from relay_controller.channels import (
    REFUSED,
    TIMEOUT_SECONDS,
    Channel,
    ChannelError,
    error_word,
)
from relay_controller.messages import Message
from relay_controller.notices import Notice, Notifier
from relay_domain.outbox import Delivery, DeliveryState, Failed, Sent
from relay_store.budget import request_budget
from relay_store.errors import DamagedOutboxError, StoreUnavailableError
from relay_store.outbox import OutboxRecords

PER_CYCLE = 2
PER_WINDOW = 6
WINDOW = timedelta(minutes=10)
PER_DAY = 30
DAY = timedelta(days=1)
FIRST_WAIT = 60
LONGEST_WAIT = 900
STORE_SECONDS = 3.0
REFUSALS_IN_A_ROW = 3
MAX_TRIES = 20
MAX_TRYING = timedelta(minutes=30)
DEFAULT_CAUSE = "the token and user key"


def refused_reason(cause: str) -> str:
    return f"the notification service refused three messages in a row; check {cause}"


REFUSED_REASON = refused_reason(DEFAULT_CAUSE)


def wait_after(failures: int) -> timedelta:
    """The wait after the `failures`th failure in a row: a minute, doubling, 15 minutes at most."""
    return timedelta(seconds=min(FIRST_WAIT * (1 << min(max(failures, 1) - 1, 16)), LONGEST_WAIT))


class Sender:
    """Sends the messages due this cycle through one channel and records each outcome.

    At most `PER_CYCLE` sends a cycle, urgent first and then oldest. A failure that may pass backs
    every send off in memory, for the service's `retry_after` or a doubling wait, until the message
    has failed `MAX_TRIES` times in all or this process has failed at it for `MAX_TRYING`, when
    it is dropped as undeliverable for this process only: its stored delivery stays failed, and a
    later process tries it once more before any bound applies. A refusal closes that one message
    for good; `REFUSALS_IN_A_ROW` with no send accepted between them stop sending
    for the process and write one notice. At most `PER_WINDOW` messages in ten minutes and
    `PER_DAY` in a day go out, counted from this process's sends alone since the outbox lists no
    deliveries by time; an urgent message goes up to twice that. The outbox calls of a cycle share
    `STORE_SECONDS`, spent as they are made. A send whose record failed is recorded again at the
    start of the next cycle. `dropped` counts the messages given up on or refused in this process. Nothing
    here raises.
    """

    def __init__(
        self,
        outbox: OutboxRecords,
        channel: Channel,
        notifier: Notifier,
        clock: Callable[[], datetime],
        say: Callable[[str], None],
    ) -> None:
        self._outbox = outbox
        self._channel = channel
        self._reason = refused_reason(getattr(channel, "refusal_cause", DEFAULT_CAUSE))
        self._notifier = notifier
        self._clock = clock
        self._say = say
        self._closed: set[str] = set()
        self._trying: dict[str, datetime] = {}
        self._unrecorded: dict[str, tuple[str, datetime]] = {}
        self._sends: deque[datetime] = deque()
        self._failures = 0
        self._refusals = 0
        self._not_before: datetime | None = None
        self._stopped = False
        self._used = 0.0
        self.dropped = 0

    def send(self, due: Collection[Message]) -> None:
        self._used = 0.0
        try:
            if not self._flush() or not due or self._stopped:
                return
            now = self._clock()
            if self._not_before is not None and now < self._not_before:
                return
            self._send(due)
        except Exception as error:
            self._say(
                f"loop: sending notifications stopped for this cycle ({type(error).__name__})"
            )

    @contextmanager
    def _store(self) -> Iterator[None]:
        """Outbox calls made inside share what is left of `STORE_SECONDS` for this cycle."""
        left = STORE_SECONDS - self._used
        if left <= 0:
            raise StoreUnavailableError("the outbox took the cycle's time")
        started = self._clock()
        try:
            with request_budget(left):
                yield
        finally:
            self._used += (self._clock() - started).total_seconds()

    def _send(self, due: Collection[Message]) -> None:
        open_ = [message for message in due if message.key not in self._closed]
        with self._store():
            known = self._known([message.key for message in open_])
        now = self._clock()
        waiting = [message for message in open_ if self._open(message, known, now)]
        waiting.sort(key=lambda message: (not message.urgent, message.at))
        sent = 0
        for message in waiting:
            if sent == PER_CYCLE or self._stopped:
                return
            if not self._allowed(message, self._clock()):
                continue
            sent += 1
            if not self._deliver(message):
                return

    def abandoned(self, due: Collection[Message]) -> int:
        """How many notices this process stopped trying for any reason: given up after repeated
        failures, refused for good, or left unsent once refusals stopped the sender."""
        if not self._stopped:
            return self.dropped
        return self.dropped + sum(1 for message in due if message.key not in self._closed)

    def settled(self, due: Collection[Message]) -> bool:
        """Whether nothing is left that a later cycle would send or record: every message in `due`
        is closed, as sent, refused or damaged, and no send waits for its record. A sender stopped
        by refusals sends nothing more, so it is settled."""
        if self._stopped:
            return True
        return not self._unrecorded and all(message.key in self._closed for message in due)

    def _flush(self) -> bool:
        """Record the sends whose record failed; False if one still fails."""
        for key, (kind, at) in list(self._unrecorded.items()):
            try:
                with self._store():
                    self._outbox.record(key, kind, Sent(), at)
            except DamagedOutboxError:
                self._skip(key)
            except Exception as error:
                self._say(
                    f"loop: a sent notification could not be recorded ({type(error).__name__})"
                )
                return False
            del self._unrecorded[key]
        return True

    def _known(self, keys: list[str]) -> dict[str, Delivery]:
        try:
            return self._outbox.known(keys)
        except DamagedOutboxError:
            pass
        found: dict[str, Delivery] = {}
        for key in keys:
            try:
                found.update(self._outbox.known([key]))
            except DamagedOutboxError:
                self._skip(key)
        return found

    def _skip(self, key: str) -> None:
        self._unrecorded.pop(key, None)
        if key not in self._closed:
            self._closed.add(key)
            self._say("loop: a delivery record is damaged, so its message is not sent")

    def _open(self, message: Message, known: dict[str, Delivery], now: datetime) -> bool:
        if message.key in self._closed:
            return False
        delivery = known.get(message.key)
        if delivery is None:
            return True
        if delivery.state is not DeliveryState.FAILED or delivery.error == REFUSED:
            self._closed.add(message.key)
            return False
        if self._trying_too_long(message.key, now):
            self._give_up(message.key, delivery)
            return False
        return delivery.last_tried_at + wait_after(delivery.tries) <= now

    def _trying_too_long(self, key: str, now: datetime) -> bool:
        """Whether this process has been failing to send `key` for `MAX_TRYING`."""
        began = self._trying.get(key)
        return began is not None and now - began >= MAX_TRYING

    def _give_up(self, key: str, delivery: Delivery) -> None:
        """Stop trying `key` in this process; the stored delivery stays failed for a later one."""
        if key in self._closed:
            return
        self._closed.add(key)
        if delivery.state is DeliveryState.FAILED:
            self.dropped += 1
            self._say(
                f"loop: a notification was dropped as undeliverable after {delivery.tries} tries "
                f"({delivery.error})"
            )

    def _allowed(self, message: Message, now: datetime) -> bool:
        while self._sends and self._sends[0] <= now - DAY:
            self._sends.popleft()
        recent = sum(1 for sent in self._sends if sent > now - WINDOW)
        scale = 2 if message.urgent else 1
        return recent < PER_WINDOW * scale and len(self._sends) < PER_DAY * scale

    def _deliver(self, message: Message) -> bool:
        """Send one message and record it; False when the rest of the cycle should not send."""
        started = self._clock()
        try:
            self._channel.send(message)
        except ChannelError as error:
            return self._failed(message, error_word(error), error)
        except Exception as error:
            return self._failed(message, type(error).__name__, None)
        finished = self._clock()
        self._failures = 0
        self._refusals = 0
        self._not_before = None
        self._sends.append(finished)
        self._closed.add(message.key)
        self._unrecorded[message.key] = (message.kind.value, finished)
        recorded = self._flush()
        return recorded and finished - started < timedelta(seconds=TIMEOUT_SECONDS)

    def _failed(self, message: Message, word: str, error: ChannelError | None) -> bool:
        now = self._clock()
        refused = error is not None and error.permanent
        if refused:
            self._closed.add(message.key)
            self._say(
                "loop: a notification was dropped as undeliverable "
                f"({getattr(error, 'code', None) or word})"
            )
            self._refusals += 1
            self.dropped += 1
            if self._refusals >= REFUSALS_IN_A_ROW:
                self._stopped = True
                self._say(f"loop: {self._reason}; no more will be sent")
                self._tell(now)
        else:
            self._failures += 1
            self._trying.setdefault(message.key, now)
            retry = None if error is None else error.retry_after
            wait = timedelta(seconds=retry) if retry is not None else wait_after(self._failures)
            self._not_before = now + wait
            self._say(f"loop: a notification was not sent ({word}); next try in {wait}")
        try:
            with self._store():
                kept = self._outbox.record(message.key, message.kind.value, Failed(word), now)
        except DamagedOutboxError:
            self._skip(message.key)
        else:
            if not refused and (kept.tries >= MAX_TRIES or self._trying_too_long(message.key, now)):
                self._give_up(message.key, kept)
        return refused and not self._stopped

    def _tell(self, now: datetime) -> None:
        try:
            self._notifier.notify(Notice("", "", self._reason, 1, now))
        except Exception as error:
            self._say(f"loop: the notice of a refusal was not delivered ({type(error).__name__})")
