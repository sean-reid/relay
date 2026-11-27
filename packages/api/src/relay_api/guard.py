"""Authenticate and bound the body before the request is routed, so every request meets both."""

import logging

import anyio.to_thread
from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from relay_api.auth import Authenticate, scope_for
from relay_api.errors import ApiError, respond

LOG = logging.getLogger("relay_api")
MAX_BODY_BYTES = 5 << 20
PRINCIPAL = "relay.principal"


def _too_large() -> ApiError:
    return ApiError(413, "too_large", "The request body is too large.")


class Guard:
    """Refuses a request without a valid caller, or with a body over the cap, before routing.

    A body without a declared length is read here, up to the cap, and handed on whole.
    """

    def __init__(self, app: ASGIApp, authenticate: Authenticate) -> None:
        self._app = app
        self._authenticate = authenticate

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request = Request(scope)
        try:
            scope[PRINCIPAL] = await anyio.to_thread.run_sync(
                self._authenticate, request, scope_for(request.method)
            )
            declared = request.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
                raise _too_large()
            if not declared.isdigit():
                receive = await _buffered(receive)
        except ApiError as error:
            await respond(error)(scope, receive, send)
            return
        except Exception as error:
            LOG.error("authentication failed unexpectedly: %s", type(error).__name__)
            failure = ApiError(500, "internal_error", "The API failed unexpectedly.")
            await respond(failure)(scope, receive, send)
            return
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
