"""Reads the provider's own events out of a stream as it passes through to the worker."""

import json
from typing import Any

_KEPT = ("message_start", "message_delta", "message_stop")


class StreamObserver:
    """Collects the events that carry identity and usage. It never alters the stream."""

    def __init__(self) -> None:
        self._buffer = b""
        self.events: list[dict[str, Any]] = []
        self.stopped = False

    def feed(self, chunk: bytes | str) -> None:
        self._buffer += chunk.encode() if isinstance(chunk, str) else chunk
        *frames, self._buffer = self._buffer.replace(b"\r\n", b"\n").split(b"\n\n")
        for frame in frames:
            for line in frame.split(b"\n"):
                if not line.startswith(b"data:"):
                    continue
                try:
                    event = json.loads(line[5:])
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") in _KEPT:
                    self.events.append(event)
                    self.stopped = self.stopped or event["type"] == "message_stop"

    @property
    def message(self) -> dict[str, Any]:
        for event in self.events:
            message = event.get("message")
            if event["type"] == "message_start" and isinstance(message, dict):
                return message
        return {}
