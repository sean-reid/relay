import asyncio
from typing import Any

from fastapi import Request
from starlette.types import Message, Receive, Scope, Send

from relay_api.auth import Principal
from relay_api.errors import ApiError
from relay_api.guard import MAX_BODY_BYTES, PRINCIPAL, Guard
from relay_store.budget import clip


class Stub:
    """An app that records what reached it."""

    def __init__(self) -> None:
        self.bodies: list[bytes] = []
        self.budget_end: float | None = None
        self.principal: Any = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        self.bodies.append(body)
        self.principal = scope.get(PRINCIPAL)
        self.budget_end = clip(float("inf"))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})


def allow(request: Request, scope: str) -> Principal:
    return Principal("someone")


def refuse(request: Request, scope: str) -> Principal:
    raise ApiError(401, "unauthorized", "no")


def run(
    guard: Guard,
    chunks: list[bytes],
    headers: list[tuple[bytes, bytes]] | None = None,
    kind: str = "http",
) -> list[Message]:
    sent: list[Message] = []
    pending = [
        {"type": "http.request", "body": chunk, "more_body": number < len(chunks) - 1}
        for number, chunk in enumerate(chunks)
    ]

    async def receive() -> Message:
        return pending.pop(0) if pending else {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    scope: Scope = {
        "type": kind,
        "method": "POST",
        "path": "/x",
        "headers": headers or [],
        "query_string": b"",
    }
    asyncio.run(guard(scope, receive, send))
    return sent


def status(sent: list[Message]) -> int:
    return int(sent[0]["status"])


def test_a_refused_caller_never_reaches_the_app() -> None:
    app = Stub()
    sent = run(Guard(app, refuse), [b"{}"])
    assert status(sent) == 401
    assert app.bodies == []


def test_the_body_reaches_the_app_whole_with_the_caller_and_a_budget() -> None:
    app = Stub()
    sent = run(Guard(app, allow, request_seconds=5), [b"ab", b"cd", b"ef"])
    assert status(sent) == 200
    assert app.bodies == [b"abcdef"]
    assert app.principal == Principal("someone")
    assert app.budget_end is not None
    assert app.budget_end != float("inf")


def test_a_body_bigger_than_it_declared_is_counted_as_it_arrives() -> None:
    app = Stub()
    big = b"x" * (MAX_BODY_BYTES + 1)
    sent = run(Guard(app, allow), [big], headers=[(b"content-length", b"10")])
    assert status(sent) == 413
    assert app.bodies == []


def test_a_chunked_body_over_the_cap_is_refused() -> None:
    app = Stub()
    chunk = b"x" * (MAX_BODY_BYTES // 2 + 1)
    assert status(run(Guard(app, allow), [chunk, chunk])) == 413
    assert app.bodies == []


def test_a_declared_length_over_the_cap_is_refused_without_reading() -> None:
    app = Stub()
    header = [(b"content-length", str(MAX_BODY_BYTES + 1).encode())]
    assert status(run(Guard(app, allow), [b"x"], headers=header)) == 413


def test_a_content_length_that_is_not_ascii_digits_is_a_400() -> None:
    for value in ("²".encode(), b"abc", b"-1", b"1.5", b""):
        app = Stub()
        sent = run(Guard(app, allow), [b"ok"], headers=[(b"content-length", value)])
        assert status(sent) == 400
        assert app.bodies == []


def test_a_websocket_is_closed_and_never_reaches_the_app() -> None:
    app = Stub()
    sent = run(Guard(app, allow), [], kind="websocket")
    assert [message["type"] for message in sent] == ["websocket.close"]
    assert app.bodies == []


def test_an_unknown_scope_type_is_dropped() -> None:
    app = Stub()
    assert run(Guard(app, allow), [], kind="other") == []
    assert app.bodies == []


def test_lifespan_passes_through() -> None:
    seen: list[str] = []

    async def lifespan_app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    asyncio.run(Guard(lifespan_app, allow)({"type": "lifespan"}, _never, _never_send))
    assert seen == ["lifespan"]


async def _never() -> Message:
    raise AssertionError("not read")


async def _never_send(message: Message) -> None:
    raise AssertionError("not sent")


def test_an_unexpected_failure_while_authenticating_is_a_500_not_a_crash() -> None:
    def broken(request: Request, scope: str) -> Principal:
        raise RuntimeError("secret detail")

    sent = run(Guard(Stub(), broken), [b"{}"])
    assert status(sent) == 500
    assert b"secret detail" not in b"".join(message.get("body", b"") for message in sent)


def test_the_budget_ends_with_the_request_it_was_given_to() -> None:
    app = Stub()
    guard = Guard(app, allow, request_seconds=5)

    async def two_requests() -> float:
        for _ in range(2):

            async def receive() -> Message:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: Message) -> None:
                return None

            scope: Scope = {"type": "http", "method": "GET", "path": "/", "headers": []}
            await guard(scope, receive, send)
        return clip(float("inf"))

    assert asyncio.run(two_requests()) == float("inf")
    assert app.budget_end is not None
    assert app.budget_end != float("inf")
