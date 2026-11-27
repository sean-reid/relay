"""HTTP calls to the sign-in service: no redirects, no compression, a size cap, a deadline."""

import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import httpx2

TIMEOUT_SECONDS = 10
DEADLINE_SECONDS = 30
MAX_BODY_BYTES = 65536


class TooLargeError(ValueError):
    """The response body went past the cap."""

    def __init__(self, message: str, read: int) -> None:
        super().__init__(message)
        self.read = read


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Mapping[str, str]
    body: bytes


def request(
    method: str,
    url: str,
    form: dict[str, str] | None = None,
    limit: int = MAX_BODY_BYTES,
    deadline: float = DEADLINE_SECONDS,
) -> tuple[int, bytes]:
    """Send one request and return the status and body.

    Raises ConnectionError when the service cannot be reached, answers in a compressed
    encoding, or takes longer than deadline seconds in all, and TooLargeError past limit bytes.
    """
    reply = send(method, url, form=form, limit=limit, deadline=deadline)
    return reply.status, reply.body


def send(
    method: str,
    url: str,
    *,
    form: dict[str, str] | None = None,
    content: bytes | Iterable[bytes] | None = None,
    headers: Mapping[str, str] | None = None,
    limit: int = MAX_BODY_BYTES,
    deadline: float = DEADLINE_SECONDS,
    timeout: float = TIMEOUT_SECONDS,
) -> Reply:
    """Send one request with the headers and body given and return the whole reply.

    The failures are those of `request`; `timeout` bounds each connect, write, and read.
    """
    cutoff = time.monotonic() + deadline
    try:
        with httpx2.stream(
            method,
            url,
            data=form,
            content=content,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                **(headers or {}),
            },
            timeout=min(timeout, deadline),
            follow_redirects=False,
        ) as response:
            encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
            if encoding not in ("", "identity"):
                raise ConnectionError(f"the response from {url} is {encoding} encoded")
            body = bytearray()
            for chunk in response.iter_raw():
                body += chunk
                if len(body) > limit:
                    raise TooLargeError(
                        f"the response from {url} is larger than {limit} bytes", len(body)
                    )
                if time.monotonic() > cutoff:
                    raise ConnectionError(f"the response from {url} took longer than {deadline:g}s")
            return Reply(response.status_code, dict(response.headers), bytes(body))
    except (httpx2.HTTPError, httpx2.InvalidURL) as error:
        raise ConnectionError(str(error)) from None
