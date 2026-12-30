"""One post to a phone service with the standard library: no proxy, no redirect, a bounded reply,
and an end to the wait wherever it is."""

import http.client
import threading
import urllib.request
import zlib
from collections.abc import Mapping
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from relay_domain import ntfy, pushover
from relay_domain.phone import MAX_REPLY, Notice, UndeliveredError

TIMEOUT_SECONDS = 5.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def deliver(url: str, form: dict[str, str], timeout: float = TIMEOUT_SECONDS) -> None:
    """Posts `form` to Pushover; returns on an acceptance, else raises `UndeliveredError`."""
    request = urllib.request.Request(url, data=urlencode(form).encode(), method="POST")
    pushover.judge(*_post("Pushover", request, timeout))


def publish(
    url: str,
    topic: str,
    token: str | None,
    notice: Notice,
    timeout: float = TIMEOUT_SECONDS,
) -> None:
    """Publishes `notice` to the ntfy server at `url`, as `deliver` does for Pushover."""
    headers: Mapping[str, str] = {"Content-Type": "application/json"}
    if token:
        headers = {**headers, "Authorization": f"Bearer {token}"}
    content = ntfy.publication(topic, notice)
    request = urllib.request.Request(url, data=content, headers=dict(headers), method="POST")
    ntfy.judge(*_post("ntfy", request, timeout))


def _post(
    service: str, request: urllib.request.Request, timeout: float
) -> tuple[int, bytes, str | None]:
    """The status, body and Retry-After of the reply. A socket timeout bounds each read, not the
    whole exchange, so the post runs on a thread that is waited for no longer than that."""
    replies: list[tuple[int, bytes, str | None]] = []
    failures: list[str] = []

    def work() -> None:
        try:
            replies.append(_exchange(request, timeout))
        except (URLError, OSError, http.client.HTTPException) as error:
            late = isinstance(error, TimeoutError) or isinstance(
                getattr(error, "reason", None), TimeoutError
            )
            failures.append("did not answer in time" if late else "could not be reached")
        except Exception:
            failures.append("could not be reached")

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(timeout + 1)
    if replies:
        return replies[0]
    why = failures[0] if failures else "did not answer in time"
    raise UndeliveredError(f"{service} {why}")


def _exchange(request: urllib.request.Request, timeout: float) -> tuple[int, bytes, str | None]:
    try:
        with _OPENER.open(request, timeout=timeout) as reply:
            return reply.status, _body(reply), reply.headers.get("Retry-After")
    except HTTPError as error:
        with error:
            return error.code, _body(error), error.headers.get("Retry-After")


def _body(reply: Any) -> bytes:
    """The reply's bytes, at most `MAX_REPLY` plus one, with a gzip coding undone."""
    raw: bytes = reply.read(MAX_REPLY + 1)
    coding = str(reply.headers.get("Content-Encoding", "")).strip().lower()
    if coding in ("", "identity"):
        return raw
    if coding != "gzip":
        return b""
    try:
        return zlib.decompressobj(wbits=31).decompress(raw, MAX_REPLY + 1)
    except zlib.error:
        return b""
