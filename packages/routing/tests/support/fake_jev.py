"""A local HTTP server that speaks the Jev wire format and records what it receives."""

import contextlib
import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

MODEL = "jev-1.14.0"


@dataclass
class Reply:
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    model: str = MODEL
    input_tokens: int = 510
    drop_answers: int = 0
    stall_seconds: float = 0.0
    drip_seconds: float = 0.0
    echo_header: bool = False


def _answer(question: dict[str, Any]) -> dict[str, Any]:
    kind = question["type"]
    if kind == "choice":
        names = list(question["criteria"])
        rest = 0.3 / max(len(names) - 1, 1)
        probabilities = {name: 0.7 if name == names[0] else rest for name in names}
        return {
            "type": "choice",
            "choice": names[0],
            "confidence": 0.7,
            "probabilities": probabilities,
        }
    if kind == "score":
        levels = len(question["criteria"])
        legend = {str(level): text for level, text in enumerate(question["criteria"])}
        probabilities = {str(level): 1 / levels for level in range(levels)}
        return {
            "type": "score",
            "score": (levels - 1) / 2,
            "confidence": 1 / levels,
            "legend": legend,
            "probabilities": probabilities,
        }
    return {"type": "noul", "noul": 0.8}


class FakeJev:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.peak_in_flight = 0
        self.accepted = 0
        self.open_connections = 0
        self.hold_seconds = 0.0
        self._script: list[Reply] = []
        self._in_flight = 0
        self._lock = threading.Lock()
        self._release = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                with fake._lock:
                    fake.accepted += 1
                    fake.open_connections += 1

            def finish(self) -> None:
                with fake._lock:
                    fake.open_connections -= 1
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    super().finish()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                fake._handle(self, body)

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def script(self, *replies: Reply) -> None:
        """Queue replies for the next requests; once empty, every request gets a normal answer."""
        self._script.extend(replies)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._release.set()
        self._server.shutdown()
        self._server.server_close()

    def _handle(self, handler: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        with self._lock:
            self.requests.append(
                {"path": handler.path, "headers": dict(handler.headers), "body": body}
            )
            self._in_flight += 1
            self.peak_in_flight = max(self.peak_in_flight, self._in_flight)
            reply = self._script.pop(0) if self._script else Reply()
        try:
            time.sleep(self.hold_seconds)
            if reply.stall_seconds:
                self._release.wait(reply.stall_seconds)
            with self._lock:
                self._in_flight -= 1
            self._respond(handler, reply, body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _respond(self, handler: BaseHTTPRequestHandler, reply: Reply, body: dict[str, Any]) -> None:
        if reply.body is not None:
            payload = reply.body
        elif reply.status != 200:
            echoed = handler.headers.get("Authorization", "")
            payload = json.dumps({"error": f"refused {echoed}"}).encode()
        else:
            names = list(body["questions"])
            if reply.drop_answers:
                names = names[: -reply.drop_answers]
            answers = {name: _answer(body["questions"][name]) for name in names}
            usage = {"input_tokens": reply.input_tokens, "output_tokens": 7}
            payload = json.dumps(
                {"model": reply.model, "answers": answers, "usage": usage}
            ).encode()
        handler.send_response(reply.status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        for name, value in reply.headers.items():
            handler.send_header(name, value)
        if reply.echo_header:
            handler.send_header("X-Echo", handler.headers.get("Authorization", ""))
        handler.end_headers()
        if not reply.drip_seconds:
            handler.wfile.write(payload)
            return
        for index in range(len(payload)):
            handler.wfile.write(payload[index : index + 1])
            handler.wfile.flush()
            if self._release.wait(reply.drip_seconds):
                return
