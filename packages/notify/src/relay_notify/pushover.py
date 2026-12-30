"""One post to Pushover with the standard library: no proxy, no redirect, a bounded reply."""

import http.client
import urllib.request
import zlib
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode

from relay_domain.phone import MAX_REPLY, UndeliveredError
from relay_domain.pushover import judge

TIMEOUT_SECONDS = 5.0


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def deliver(url: str, form: dict[str, str], timeout: float = TIMEOUT_SECONDS) -> None:
    """Posts `form` to `url`; returns on an acceptance, else raises `UndeliveredError`."""
    request = urllib.request.Request(url, data=urlencode(form).encode(), method="POST")
    try:
        with _OPENER.open(request, timeout=timeout) as reply:
            status, body, wait = reply.status, _body(reply), reply.headers.get("Retry-After")
    except HTTPError as error:
        with error:
            status, body, wait = error.code, _body(error), error.headers.get("Retry-After")
    except (URLError, OSError, http.client.HTTPException) as error:
        late = isinstance(error, TimeoutError) or isinstance(
            getattr(error, "reason", None), TimeoutError
        )
        raise UndeliveredError(
            "Pushover did not answer in time" if late else "Pushover could not be reached"
        ) from None
    judge(status, body, wait)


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
