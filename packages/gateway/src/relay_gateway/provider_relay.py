"""A relay between the proxy and the provider that waits out the provider's rate limit.

LiteLLM keeps neither the headers of an upstream error nor a hook around the call, so the wait
lives here: a rate-limit 429 is held back and sent again after the provider's `retry-after`,
and the proxy sees only the answer that follows.
"""

import asyncio
import json
import math
import random
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from relay_gateway.runtime import current

ATTEMPT_HEADER = "x-relay-attempt"
REQUEST_HEADER = "x-relay-request"
SPEND_CAP_CODE = "enforced_spend_limit_reached"
LONGEST_WAIT = 60.0
TOTAL_WAIT = 120.0
FIRST_BACKOFF = 1.0
JITTER = 0.25
_POLL = 0.25
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
_NOT_FORWARDED = frozenset(
    {"host", "content-length", "accept-encoding", "connection", ATTEMPT_HEADER, REQUEST_HEADER}
)
_NOT_RETURNED = frozenset(
    {b"content-encoding", b"content-length", b"transfer-encoding", b"connection"}
)


def is_rate_limit(status: int, body: str) -> bool:
    """Whether an answer is the provider's request or token rate limit: a 429 `rate_limit_error`
    envelope that is not the account's spend cap."""
    if status != 429:
        return False
    try:
        envelope = json.loads(body)
    except ValueError:
        return False
    error = envelope.get("error") if isinstance(envelope, dict) else None
    if not isinstance(error, dict) or error.get("type") != "rate_limit_error":
        return False
    details = error.get("details")
    return not (isinstance(details, dict) and details.get("error_code") == SPEND_CAP_CODE)


def retry_after(headers: Mapping[str, str]) -> float | None:
    """The seconds the provider's `retry-after` asks for, as a number or an HTTP date, 0 when it
    is absent and None when it is neither."""
    said = headers.get("retry-after")
    if said is None:
        return 0.0
    try:
        seconds = float(said)
    except ValueError:
        seconds = None
    if seconds is not None:
        return max(seconds, 0.0) if math.isfinite(seconds) else None
    try:
        when = parsedate_to_datetime(said)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        return None
    return max((when - datetime.now(UTC)).total_seconds(), 0.0)


def wait_before_retry(asked: float, retries: int) -> float:
    """Seconds to wait before the next try: what the provider asked or a doubling backoff,
    whichever is longer, plus jitter that only adds."""
    base = max(asked, FIRST_BACKOFF * 2.0**retries)
    return base + random.uniform(0, JITTER * base)


def _too_long(delay: float, waited: float, asked: float) -> bool:
    return asked > LONGEST_WAIT or waited + delay > TOTAL_WAIT


async def _client_left(request: Request, seconds: float) -> bool:
    """Wait `seconds`, and say whether the client went away before they passed."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while (left := end - loop.time()) > 0:
        await asyncio.sleep(min(left, _POLL))
        if await request.is_disconnected():
            return True
    return False


def _known(scope: str | None) -> bool:
    """Whether `scope` is an attempt this gateway admitted and has not revoked."""
    if scope is None:
        return False
    gateway = current()
    return scope in gateway.tally and not gateway.admitter.is_revoked(scope)


def relay_app(upstream: str) -> Starlette:
    """Forward every request to `upstream` and give back its answer, except that a rate-limit 429
    to an attempt's request is waited out and the request sent again."""
    client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False)

    async def forward(request: Request) -> Response:
        url = upstream.rstrip("/") + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        headers = [
            (name, value) for name, value in request.headers.items() if name not in _NOT_FORWARDED
        ]
        body = await request.body()
        scope = request.headers.get(ATTEMPT_HEADER)
        retries, waited = 0, 0.0
        while True:
            sent = client.build_request(request.method, url, headers=headers, content=body)
            answer = await client.send(sent, stream=True)
            if answer.status_code != 429:
                return _passed(answer)
            text = (await answer.aread()).decode(errors="replace")
            await answer.aclose()
            if not _known(scope) or not is_rate_limit(429, text):
                return _buffered(answer)
            gateway = current()
            if retries == 0:
                gateway.rate_limited()
            asked = retry_after(answer.headers)
            if asked is None:
                return _buffered(answer)
            gateway.keep_rate_limits(str(scope), answer.headers)
            delay = wait_before_retry(asked, retries)
            if _too_long(delay, waited, asked):
                return _buffered(answer)
            gateway.rate_limit_waited(str(scope))
            if await _client_left(request, delay):
                gateway.abandoned(str(scope), request.headers.get(REQUEST_HEADER))
                return _buffered(answer)
            retries, waited = retries + 1, waited + delay

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        yield
        await client.aclose()

    return Starlette(
        routes=[Route("/{path:path}", forward, methods=["GET", "POST"])], lifespan=lifespan
    )


def _returned(answer: httpx.Response) -> list[tuple[bytes, bytes]]:
    return [
        (name, value) for name, value in answer.headers.raw if name.lower() not in _NOT_RETURNED
    ]


def _buffered(answer: httpx.Response) -> Response:
    response = Response(answer.content, status_code=answer.status_code)
    response.raw_headers = [
        *_returned(answer),
        (b"content-length", str(len(answer.content)).encode()),
    ]
    return response


def _passed(answer: httpx.Response) -> Response:
    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in answer.aiter_bytes():
                yield chunk
        finally:
            await answer.aclose()

    response = StreamingResponse(body(), status_code=answer.status_code)
    response.raw_headers = _returned(answer)
    return response
