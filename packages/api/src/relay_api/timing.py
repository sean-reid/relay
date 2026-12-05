"""One log line per request: the route, the status, and what the store calls cost."""

import contextlib
import json
import sys
import time
from collections.abc import Callable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from relay_store.calls import Calls, counting

UNMATCHED = "unmatched"
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})


def to_stdout(line: str) -> None:
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def describe(scope: Scope, status: int, started: float, calls: Calls) -> str:
    """The line for one request. The route is its template, never the path, query or a header."""
    route = scope.get("route")
    return json.dumps(
        {
            "msg": "request",
            "method": scope["method"] if scope["method"] in METHODS else "other",
            "route": getattr(route, "path", UNMATCHED),
            "status": status,
            "ms": round((time.monotonic() - started) * 1000, 1),
            "ddb_calls": calls.count["dynamodb"],
            "ddb_ms": round(calls.seconds["dynamodb"] * 1000, 1),
            "s3_calls": calls.count["s3"],
            "s3_ms": round(calls.seconds["s3"] * 1000, 1),
        },
        separators=(",", ":"),
    )


class Timing:
    """Outside the guard, so a refused request is logged too. The store seconds of calls that ran
    in parallel add up, so they can exceed the total."""

    def __init__(self, app: ASGIApp, emit: Callable[[str], None] = to_stdout) -> None:
        self._app = app
        self._emit = emit

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started = time.monotonic()
        status = 500

        async def watching(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        with counting() as calls:
            try:
                await self._app(scope, receive, watching)
            finally:
                with contextlib.suppress(Exception):
                    self._emit(describe(scope, status, started, calls))
