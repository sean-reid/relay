"""One message to several services: it is sent when any of them takes it."""

from collections import OrderedDict
from collections.abc import Callable, Sequence

from relay_controller.channels import Channel, ChannelError
from relay_controller.messages import Message

REMEMBERED = 1000


class FanOut:
    """Sends through every channel of `sinks`, each under its name.

    A send succeeds when any sink accepts. It raises a permanent error only when every sink
    refused permanently; otherwise the error may pass and asks for the longest wait any sink
    asked for. A sink that accepted a message is not sent it again by this process.
    """

    def __init__(
        self, sinks: Sequence[tuple[str, Channel]], say: Callable[[str], None] | None = None
    ) -> None:
        self._sinks = tuple(sinks)
        self._say = say
        self._taken: OrderedDict[str, set[str]] = OrderedDict()
        self.refusal_cause = " and ".join(
            str(getattr(sink, "refusal_cause", name)) for name, sink in self._sinks
        )

    def __repr__(self) -> str:
        return f"FanOut({', '.join(name for name, _ in self._sinks)})"

    def send(self, message: Message) -> None:
        taken = self._taken.get(message.key, set())
        failed: list[tuple[str, ChannelError]] = []
        for name, sink in self._sinks:
            if name in taken:
                continue
            try:
                sink.send(message)
            except ChannelError as error:
                failed.append((name, error))
            except Exception as error:
                failed.append((name, ChannelError(f"{name} failed ({type(error).__name__})")))
            else:
                taken.add(name)
        if taken:
            self._keep(message.key, taken)
            for _, failure in failed:
                if self._say is not None:
                    self._say(f"loop: one service did not take a notification: {failure}")
            return
        errors = [error for _, error in failed]
        waits = [error.retry_after for error in errors if error.retry_after is not None]
        raise ChannelError(
            "; ".join(str(error) for error in errors),
            retry_after=max(waits, default=None),
            permanent=all(error.permanent for error in errors),
        )

    def _keep(self, key: str, taken: set[str]) -> None:
        self._taken[key] = taken
        self._taken.move_to_end(key)
        while len(self._taken) > REMEMBERED:
            self._taken.popitem(last=False)
