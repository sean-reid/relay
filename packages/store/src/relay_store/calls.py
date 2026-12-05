"""A count of the store calls one caller makes, kept in the calling context.

Every boto3 client the stores build is watched here, so one place sees every DynamoDB and S3
call. The count follows the context into the threads a request fans out to.
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

SERVICES = ("dynamodb", "s3")
_STARTED = "relay_call_started"


class Calls:
    """Calls made and seconds spent in them, by service. Calls in parallel add their seconds."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.count = dict.fromkeys(SERVICES, 0)
        self.seconds = dict.fromkeys(SERVICES, 0.0)

    def add(self, service: str, seconds: float) -> None:
        with self._lock:
            self.count[service] += 1
            self.seconds[service] += seconds


_CURRENT: ContextVar[Calls | None] = ContextVar("relay_store_calls", default=None)


@contextmanager
def counting() -> Iterator[Calls]:
    """Count every store call made inside the block, and in the threads it starts through the
    context."""
    calls = Calls()
    token = _CURRENT.set(calls)
    try:
        yield calls
    finally:
        _CURRENT.reset(token)


def watch[C](client: C, service: str) -> C:
    """`client`, reporting each call it makes to the count in force, retries included in its time."""

    def begin(context: dict[str, Any], **_: Any) -> None:
        context[_STARTED] = time.monotonic()

    def end(context: dict[str, Any], **_: Any) -> None:
        started = context.pop(_STARTED, None)
        calls = _CURRENT.get()
        if calls is not None and started is not None:
            calls.add(service, time.monotonic() - started)

    events = client.meta.events  # type: ignore[attr-defined]
    events.register(f"before-parameter-build.{service}.*", begin)
    events.register(f"after-call.{service}.*", end)
    events.register(f"after-call-error.{service}.*", end)
    return client
