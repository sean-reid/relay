"""HTTP plumbing for the Jev client: key masking in logs, a total request deadline, Retry-After."""

import itertools
import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx2

MASK = "[redacted]"
MAX_RETRY_AFTER_SECONDS = 30.0
_LOGGERS = ("typesafe_sdk", "httpx2", "httpcore2.http11", "httpcore2.connection")
_LOCK = threading.Lock()
_FORMS: dict[int, tuple[str, ...]] = {}
_TOKENS = itertools.count()
_STALE: deque[int] = deque()
_SNAPSHOT: tuple[str, ...] = ()
KEEPALIVE_SECONDS = 30.0


def _forms(key: str) -> tuple[str, ...]:
    escaped = json.dumps(key)[1:-1]
    spellings = {key, escaped}
    for text in (key, escaped):
        spellings.update({repr(text)[1:-1], repr(text.encode())[2:-1]})
    return tuple(sorted(spellings, key=len, reverse=True))


def _publish() -> None:
    """Replace the snapshot the filter reads. Callers hold the lock."""
    global _SNAPSHOT
    spellings = {form for group in _FORMS.values() for form in group}
    _SNAPSHOT = tuple(sorted(spellings, key=len, reverse=True))


def _drain() -> None:
    while _STALE:
        _FORMS.pop(_STALE.popleft(), None)


def register_key(key: str) -> int:
    """Mask the key, as sent and in its escaped spellings, in log records until it is unregistered."""
    token = next(_TOKENS)
    forms = _forms(key)
    with _LOCK:
        _drain()
        _FORMS[token] = forms
        _publish()
    return token


def unregister_key(token: int) -> None:
    with _LOCK:
        _drain()
        _FORMS.pop(token, None)
        _publish()


def unregister_later(token: int) -> None:
    """Safe from a finalizer or signal handler, which may run while the lock is held."""
    _STALE.append(token)


def registered() -> int:
    with _LOCK:
        _drain()
        _publish()
        return len(_FORMS)


class _Mask(logging.Filter):
    """Reads the snapshot without taking the lock, so a record logged anywhere cannot deadlock."""

    def filter(self, record: logging.LogRecord) -> bool:
        forms = _SNAPSHOT
        if forms:
            message = record.getMessage()
            for form in forms:
                message = message.replace(form, MASK)
            record.msg, record.args = message, None
        return True


for _name in _LOGGERS:
    logging.getLogger(_name).addFilter(_Mask())


class _BoundedStream(httpx2.SyncByteStream):
    def __init__(self, inner: httpx2.SyncByteStream, deadline: float) -> None:
        self._inner = inner
        self._deadline = deadline

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._inner:
            if time.monotonic() > self._deadline:
                raise httpx2.ReadTimeout("the response took longer than its deadline")
            yield chunk

    def close(self) -> None:
        self._inner.close()


class DeadlineTransport(httpx2.BaseTransport):
    """Fails a response whose body is still arriving after a total number of seconds."""

    def __init__(self, seconds: float, max_connections: int) -> None:
        self._seconds = seconds
        limits = httpx2.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_connections,
            keepalive_expiry=KEEPALIVE_SECONDS,
        )
        self._inner = httpx2.HTTPTransport(limits=limits)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        deadline = time.monotonic() + self._seconds
        response = self._inner.handle_request(request)
        assert isinstance(response.stream, httpx2.SyncByteStream)
        response.stream = _BoundedStream(response.stream, deadline)
        return response

    def close(self) -> None:
        self._inner.close()


def parse_retry_after(raw: str | None) -> float | None:
    """Seconds to wait from a Retry-After value: whole seconds or a future HTTP-date, else None."""
    if raw is None:
        return None
    raw = raw.strip()
    if re.fullmatch(r"[0-9]+", raw):
        return MAX_RETRY_AFTER_SECONDS if len(raw) > 9 else float(raw)
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    seconds = (when.replace(tzinfo=when.tzinfo or UTC) - datetime.now(UTC)).total_seconds()
    return seconds if seconds > 0 else None
