"""A stand-in for the provider's Messages API that records what the gateway sends it.

It simulates the wire format only. It says nothing about real billing or real model behavior.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

USAGE: dict[str, Any] = {
    "input_tokens": 16,
    "cache_creation_input_tokens": 4508,
    "cache_creation": {"ephemeral_5m_input_tokens": 4508, "ephemeral_1h_input_tokens": 0},
    "cache_read_input_tokens": 0,
    "output_tokens": 42,
    "service_tier": "standard",
    "speed": "standard",
    "inference_geo": "global",
}
RATE_LIMITS = {
    "anthropic-ratelimit-requests-limit": "4000",
    "anthropic-ratelimit-requests-remaining": "3999",
    "anthropic-ratelimit-requests-reset": "2026-12-01T10:00:30Z",
    "anthropic-ratelimit-input-tokens-limit": "2000000",
    "anthropic-ratelimit-input-tokens-remaining": "1995492",
    "anthropic-ratelimit-input-tokens-reset": "2026-12-01T10:00:31Z",
    "anthropic-ratelimit-output-tokens-limit": "400000",
    "anthropic-ratelimit-output-tokens-remaining": "399958",
    "anthropic-ratelimit-output-tokens-reset": "2026-12-01T10:00:30Z",
    "anthropic-ratelimit-tokens-limit": "2400000",
    "anthropic-ratelimit-tokens-remaining": "2395450",
    "anthropic-ratelimit-tokens-reset": "2026-12-01T10:00:30Z",
}
COUNTED_TOKENS = 4524
TRICKLE_STEP_SECONDS = 0.2
TRICKLE_WORDS = 40
TRICKLE_SECONDS = TRICKLE_STEP_SECONDS * TRICKLE_WORDS

Responder = Callable[[dict[str, Any]], list[dict[str, Any]] | None]


class FakeUpstream:
    """`responder`, when set, takes each request body and returns the content blocks to answer
    with, or None to fall back to the scenario named in the last user message."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.disconnects = 0
        self.responder: Responder | None = None
        self.failing: tuple[Any, ...] | None = None
        self.failing_headers: dict[str, str] = {}
        self.failures_left: int | None = None
        self.denied: dict[str, str] = {}
        self.raw: tuple[int, str, str] | None = None
        self._serial = 0
        self.app = Starlette(
            routes=[
                Route("/v1/messages", self._messages, methods=["POST"]),
                Route("/v1/messages/count_tokens", self._count, methods=["POST"]),
                Route("/v1/models", self._models, methods=["GET"]),
            ]
        )

    def _record(self, request: Request, body: dict[str, Any]) -> str:
        self._serial += 1
        self.requests.append(
            {
                "path": request.url.path,
                "query": request.url.query,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        return f"{self._serial:04d}"

    def sent(self, path: str = "/v1/messages") -> list[dict[str, Any]]:
        return [entry for entry in self.requests if entry["path"] == path]

    def _failure(self, model: str = "") -> Response | None:
        """The error answer every route gives while `failing` holds a status and error type, and
        the 403 a request for a model in `denied` gets, with the message kept for that model."""
        if self.raw is not None:
            status, media_type, content = self.raw
            return Response(content=content, status_code=status, media_type=media_type)
        if self.failing is None and model not in self.denied:
            return None
        if self.failing is None:
            status, kind, said, details = 403, "permission_error", self.denied[model], None
        else:
            status, kind, *rest = self.failing
            if self.failures_left is not None:
                self.failures_left -= 1
                if self.failures_left <= 0:
                    self.failing, self.failures_left = None, None
            said = rest[0] if rest else "failing"
            details = rest[1] if len(rest) > 1 else None
        error = {
            "type": "error",
            "error": {"type": kind, "message": said}
            | ({} if details is None else {"details": details}),
            "request_id": f"req_fake{self._serial:04d}",
        }
        return JSONResponse(error, status_code=status, headers=self.failing_headers)

    async def _models(self, request: Request) -> Response:
        self._record(request, {})
        if (failure := self._failure()) is not None:
            return failure
        return JSONResponse({"data": [], "has_more": False, "first_id": None, "last_id": None})

    async def _count(self, request: Request) -> Response:
        body = await request.json()
        self._record(request, body)
        if (failure := self._failure(str(body.get("model", "")))) is not None:
            return failure
        return JSONResponse({"input_tokens": COUNTED_TOKENS})

    async def _messages(self, request: Request) -> Response:
        body = await request.json()
        serial = self._record(request, body)
        headers = {"request-id": f"req_fake{serial}", **RATE_LIMITS}
        if (failure := self._failure(str(body.get("model", "")))) is not None:
            return failure
        scripted = self.responder(body) if self.responder else None
        scenario = "script" if scripted is not None else _scenario(body)

        if scenario == "echo":
            echoed = "upstream rejected: " + json.dumps(body["messages"][-1]["content"])
            return Response(status_code=502, content=echoed.encode(), headers=headers)
        if scenario == "overloaded":
            error = {
                "type": "error",
                "error": {"type": "overloaded_error", "message": "Overloaded"},
            }
            return JSONResponse(error, status_code=529, headers=headers)
        if scenario == "invalid":
            error = {
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "max_tokens: too large"},
            }
            return JSONResponse(error, status_code=400, headers=headers)

        model = "claude-haiku-5-5" if scenario == "other_model" else body["model"]
        message_content = scripted if scripted is not None else _content(scenario)
        message = {
            "id": f"msg_fake{serial}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": message_content,
            "stop_reason": "tool_use" if _calls_tool(message_content) else "end_turn",
            "stop_sequence": None,
            "usage": USAGE,
        }
        if not body.get("stream"):
            return JSONResponse(message, headers=headers)
        return StreamingResponse(
            self._stream(request, message, scenario),
            media_type="text/event-stream",
            headers=headers,
        )

    async def _stream(
        self, request: Request, message: dict[str, Any], scenario: str
    ) -> AsyncIterator[bytes]:
        start_usage = message["usage"] | {"output_tokens": 1}
        yield _sse("message_start", {"message": message | {"content": [], "usage": start_usage}})
        delivered_delta = False
        try:
            for index, block in enumerate(message["content"]):
                for event, data in _block_events(index, block):
                    yield _sse(event, data)
                    delivered_delta = delivered_delta or event == "content_block_delta"
                    if scenario == "slow" or (scenario == "trickle" and delivered_delta):
                        await asyncio.sleep(TRICKLE_STEP_SECONDS)
                        if await request.is_disconnected():
                            self.disconnects += 1
                            return
            if scenario == "truncated":
                return
            if scenario == "midstream_error":
                error = {"error": {"type": "overloaded_error", "message": "Overloaded"}}
                yield _sse("error", error)
                return
            delta_usage = {
                key: message["usage"][key]
                for key in (
                    "input_tokens",
                    "cache_creation_input_tokens",
                    "cache_read_input_tokens",
                    "output_tokens",
                )
            }
            yield _sse(
                "message_delta",
                {
                    "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                    "usage": delta_usage,
                },
            )
            yield _sse("message_stop", {})
        except asyncio.CancelledError:
            self.disconnects += 1
            raise


def _scenario(body: dict[str, Any]) -> str:
    """The last user message picks the behavior, e.g. `scenario:tool`."""
    content = body["messages"][-1]["content"]
    text = content if isinstance(content, str) else json.dumps(content)
    marker = "scenario:"
    if marker not in text:
        return "text"
    return text.split(marker, 1)[1].split()[0].strip('"}]')


def _calls_tool(content: list[dict[str, Any]]) -> bool:
    return any(block["type"] == "tool_use" for block in content)


def _content(scenario: str) -> list[dict[str, Any]]:
    thinking = {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"}
    if scenario == "tool":
        return [
            thinking,
            {"type": "text", "text": "Reading the file."},
            {
                "type": "tool_use",
                "id": "toolu_fake01",
                "name": "Read",
                "input": {"file_path": "/work/src/lib.rs"},
            },
        ]
    if scenario in ("slow", "trickle"):
        return [{"type": "text", "text": "word " * TRICKLE_WORDS}]
    return [thinking, {"type": "text", "text": "ok"}]


def _block_events(index: int, block: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    stop = ("content_block_stop", {"index": index})
    if block["type"] == "thinking":
        empty = {"type": "thinking", "thinking": "", "signature": ""}
        signature = {"type": "signature_delta", "signature": block["signature"]}
        return [
            ("content_block_start", {"index": index, "content_block": empty}),
            ("content_block_delta", {"index": index, "delta": signature}),
            stop,
        ]
    if block["type"] == "tool_use":
        start: dict[str, Any] = block | {"input": {}}
        raw = json.dumps(block["input"])
        halves = [raw[: len(raw) // 2], raw[len(raw) // 2 :]]
        return [
            ("content_block_start", {"index": index, "content_block": start}),
            *(
                (
                    "content_block_delta",
                    {"index": index, "delta": {"type": "input_json_delta", "partial_json": half}},
                )
                for half in halves
            ),
            stop,
        ]
    words = block["text"].split(" ")
    return [
        ("content_block_start", {"index": index, "content_block": {"type": "text", "text": ""}}),
        *(
            (
                "content_block_delta",
                {"index": index, "delta": {"type": "text_delta", "text": word + " "}},
            )
            for word in words
            if word
        ),
        stop,
    ]


def _sse(event: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps({"type": event} | data)
    return f"event: {event}\ndata: {payload}\n\n".encode()
