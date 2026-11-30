"""Sending what is due: two a cycle, capped, backed off after a failure, and recorded.

A crash between a send and its record repeats that one message after a restart.
"""

from collections import deque
from collections.abc import Callable, Collection
from datetime import datetime, timedelta

from relay_controller.channels import TIMEOUT_SECONDS, Channel, ChannelError, error_word
from relay_controller.messages import Message
from relay_controller.notices import Notice, Notifier
from relay_domain.outbox import Delivery, DeliveryState, Failed, Sent
from relay_store.errors import DamagedOutboxError
from relay_store.outbox import OutboxRecords

PER_CYCLE = 2
PER_WINDOW = 6
WINDOW = timedelta(minutes=10)
PER_DAY = 30
DAY = timedelta(days=1)
FIRST_WAIT = 60
LONGEST_WAIT = 900
REFUSED_REASON = "notifications are refused by the service; check the token and user key"


def wait_after(failures: int) -> timedelta:
    """The wait after the `failures`th failure in a row: a minute, doubling, 15 minutes at most."""
    return timedelta(seconds=min(FIRST_WAIT * (1 << min(max(failures, 1) - 1, 16)), LONGEST_WAIT))


class Sender:
    """Sends the messages due this cycle through one channel and records each outcome.

    At most `PER_CYCLE` sends a cycle, urgent first and then oldest. A failure that may pass backs
    every send off in memory, for the service's `retry_after` or a doubling wait; a refusal stops
    sending for the process and writes one notice. At most `PER_WINDOW` messages in ten minutes
    and `PER_DAY` in a day go out, counted from this process's sends alone since the outbox lists
    no deliveries by time; an urgent message goes up to twice that. Nothing here raises.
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
        self._notifier = notifier
        self._clock = clock
        self._say = say
        self._closed: set[str] = set()
        self._sends: deque[datetime] = deque()
        self._failures = 0
        self._not_before: datetime | None = None
        self._refused = False

    def send(self, due: Collection[Message]) -> None:
        if not due or self._refused:
            return
        now = self._clock()
        if self._not_before is not None and now < self._not_before:
            return
        try:
            self._send(due)
        except Exception as error:
            self._say(
                f"loop: sending notifications stopped for this cycle ({type(error).__name__})"
            )

    def _send(self, due: Collection[Message]) -> None:
        open_ = [message for message in due if message.key not in self._closed]
        known = self._known([message.key for message in open_])
        now = self._clock()
        waiting = [message for message in open_ if self._open(message, known, now)]
        waiting.sort(key=lambda message: (not message.urgent, message.at))
        sent = 0
        for message in waiting:
            if sent == PER_CYCLE or self._refused:
                return
            if not self._allowed(message, self._clock()):
                continue
            sent += 1
            if not self._deliver(message):
                return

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
        if key not in self._closed:
            self._closed.add(key)
            self._say("loop: a delivery record is damaged, so its message is not sent")

    def _open(self, message: Message, known: dict[str, Delivery], now: datetime) -> bool:
        if message.key in self._closed:
            return False
        delivery = known.get(message.key)
        if delivery is None:
            return True
        if delivery.state is not DeliveryState.FAILED:
            self._closed.add(message.key)
            return False
        return delivery.last_tried_at + wait_after(delivery.tries) <= now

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
            self._failed(message, error_word(error), error)
            return False
        except Exception as error:
            self._failed(message, type(error).__name__, None)
            return False
        finished = self._clock()
        self._failures = 0
        self._not_before = None
        self._sends.append(finished)
        self._closed.add(message.key)
        self._record(message, Sent(), finished)
        return finished - started < timedelta(seconds=TIMEOUT_SECONDS)

    def _failed(self, message: Message, word: str, error: ChannelError | None) -> None:
        now = self._clock()
        if error is not None and error.permanent:
            self._refused = True
            self._say(f"loop: {REFUSED_REASON}; no more will be sent")
            self._tell(now)
        else:
            self._failures += 1
            retry = None if error is None else error.retry_after
            wait = timedelta(seconds=retry) if retry is not None else wait_after(self._failures)
            self._not_before = now + wait
            self._say(f"loop: a notification was not sent ({word}); next try in {wait}")
        self._record(message, Failed(word), now)

    def _record(self, message: Message, outcome: Sent | Failed, at: datetime) -> None:
        try:
            self._outbox.record(message.key, message.kind.value, outcome, at)
        except DamagedOutboxError:
            self._skip(message.key)

    def _tell(self, now: datetime) -> None:
        try:
            self._notifier.notify(Notice("", "", REFUSED_REASON, 1, now))
        except Exception as error:
            self._say(f"loop: the notice of a refusal was not delivered ({type(error).__name__})")
