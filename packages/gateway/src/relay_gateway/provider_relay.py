"""A relay between the proxy and the provider that waits out the provider's rate limit.

LiteLLM keeps neither the headers of an upstream error nor a hook around the call, so the wait
lives here: a rate-limit 429 is held back and sent again after the provider's `retry-after`,
and the proxy sees only the answer that follows.
"""

import asyncio
import json
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

from relay_gateway.runtime import current

ATTEMPT_HEADER = "x-relay-attempt"
SPEND_CAP_CODE = "enforced_spend_limit_reached"
LONGEST_WAIT = 60.0
TOTAL_WAIT = 120.0
FIRST_BACKOFF = 1.0
JITTER = 0.25
_TIMEOUT = httpx.Timeout(600.0, connect=10.0)
_NOT_FORWARDED = frozenset(
    {"host", "content-length", "accept-encoding", "connection", ATTEMPT_HEADER}
)
_NOT_RETURNED = frozenset({"content-encoding", "content-length", "transfer-encoding", "connection"})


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


def retry_after(headers: Mapping[str, str]) -> float:
    """The seconds the provider's `retry-after` asks for, 0 when it is absent or not a number."""
    try:
        return max(float(str(headers.get("retry-after", 0))), 0.0)
    except ValueError:
        return 0.0


def wait_before_retry(headers: Mapping[str, str], retries: int) -> float:
    """Seconds to wait before the next try: the provider's `retry-after` or a doubling backoff,
    whichever is longer, plus jitter that only adds."""
    base = max(retry_after(headers), FIRST_BACKOFF * 2.0**retries)
    return base + random.uniform(0, JITTER * base)


def _too_long(delay: float, waited: float, asked: float) -> bool:
    return asked > LONGEST_WAIT or waited + delay > TOTAL_WAIT


def relay_app(
    upstream: str, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
) -> Starlette:
    """Forward every request to `upstream` and give back its answer, except that a rate-limit 429
    to an attempt's request is waited out and the request sent again."""
    client = httpx.AsyncClient(timeout=_TIMEOUT, follow_redirects=False, trust_env=False)

    async def forward(request: Request) -> Response:
        url = upstream.rstrip("/") + request.url.path
        if request.url.query:
            url += "?" + request.url.query
        headers = {
            name: value for name, value in request.headers.items() if name not in _NOT_FORWARDED
        }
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
            if scope is not None and is_rate_limit(429, text):
                current().keep_rate_limits(scope, answer.headers)
                delay = wait_before_retry(answer.headers, retries)
                if not _too_long(delay, waited, retry_after(answer.headers)):
                    if await request.is_disconnected():
                        return _buffered(answer, text)
                    current().rate_limit_waited(scope)
                    await sleep(delay)
                    retries, waited = retries + 1, waited + delay
                    continue
            return _buffered(answer, text)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        yield
        await client.aclose()

    return Starlette(
        routes=[Route("/{path:path}", forward, methods=["GET", "POST"])], lifespan=lifespan
    )


def _returned(answer: httpx.Response) -> dict[str, str]:
    return {name: value for name, value in answer.headers.items() if name not in _NOT_RETURNED}


def _buffered(answer: httpx.Response, text: str) -> Response:
    return Response(text, status_code=answer.status_code, headers=_returned(answer))


def _passed(answer: httpx.Response) -> Response:
    async def body() -> AsyncIterator[bytes]:
        async for chunk in answer.aiter_bytes():
            yield chunk

    return StreamingResponse(
        body(),
        status_code=answer.status_code,
        headers=_returned(answer),
        background=BackgroundTask(answer.aclose),
    )
