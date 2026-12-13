"""Authenticate and bound the request before it is routed, so every request meets both."""

import logging
import re

import anyio.to_thread
from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from relay_api.auth import Authenticate, scope_for
from relay_api.errors import ApiError, respond
from relay_store.budget import request_budget

LOG = logging.getLogger("relay_api")
MAX_BODY_BYTES = 5 << 20
REQUEST_SECONDS = 18.0
PRINCIPAL = "relay.principal"
PUBLIC = ("GET", "/health")
ANSWER_LINK = re.compile(r"/a/[A-Za-z0-9._-]{1,1024}(/choose)?")


def is_public(method: str, path: str) -> bool:
    """Whether the route needs no caller: the health check, and the two routes of an answer link,
    which check their own token before they read the store. Method and path match exactly."""
    if (method, path) == PUBLIC:
        return True
    found = ANSWER_LINK.fullmatch(path)
    if found is None:
        return False
    return method == ("POST" if found.group(1) else "GET")


def _too_large() -> ApiError:
    return ApiError(413, "too_large", "The request body is too large.")


class Guard:
    """Refuses a request without a valid caller, or with a body over the cap, before routing,
    and gives the store calls it makes one time budget. Only `is_public` routes need no caller.

    The body is read here, counting what arrives and not what was declared, and handed on whole.
    """

    def __init__(
        self, app: ASGIApp, authenticate: Authenticate, request_seconds: float = REQUEST_SECONDS
    ) -> None:
        self._app = app
        self._authenticate = authenticate
        self._seconds = request_seconds

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope)
        try:
            if not is_public(request.method, scope["path"]):
                scope[PRINCIPAL] = await anyio.to_thread.run_sync(
                    self._authenticate, request, scope_for(request.method)
                )
            declared = request.headers.get("content-length")
            if declared is not None:
                if not (declared.isascii() and declared.isdigit()):
                    raise ApiError(400, "malformed_request", "Content-Length is not a number.")
                if int(declared) > MAX_BODY_BYTES:
                    raise _too_large()
            receive = await _buffered(receive)
        except ApiError as error:
            await respond(error)(scope, receive, send)
            return
        except Exception as error:
            LOG.error("authentication failed unexpectedly: %s", type(error).__name__)
            failure = ApiError(500, "internal_error", "The API failed unexpectedly.")
            await respond(failure)(scope, receive, send)
            return
        with request_budget(self._seconds):
            await self._app(scope, receive, send)


async def _buffered(receive: Receive) -> Receive:
    messages: list[Message] = []
    size = 0
    while True:
        message = await receive()
        if message["type"] != "http.request":
            messages.append(message)
            break
        size += len(message.get("body", b""))
        if size > MAX_BODY_BYTES:
            raise _too_large()
        messages.append(message)
        if not message.get("more_body", False):
            break
    queue = iter(messages)

    async def replay() -> Message:
        try:
            return next(queue)
        except StopIteration:
            return await receive()

    return replay
