"""One-shot loopback HTTP listener that receives the OAuth redirect."""

import contextlib
import hmac
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import parse_qsl

CALLBACK_PATH = "/callback"
CONNECTION_SECONDS = 5.0
MAX_CONNECTIONS = 8
_PAGE = (
    b"<!doctype html><title>agentctl</title><p>You can close this tab and return to the terminal.\n"
)


class PortInUseError(OSError):
    """The callback port could not be bound."""


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port: int, state: str) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.state = state.encode()
        self.params: dict[str, str] | None = None
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(MAX_CONNECTIONS)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


class _Handler(BaseHTTPRequestHandler):
    timeout = 5
    server: _Server

    def setup(self) -> None:
        super().setup()
        self._expiry = threading.Timer(CONNECTION_SECONDS, self._expire)
        self._expiry.daemon = True
        self._expiry.start()

    def finish(self) -> None:
        self._expiry.cancel()
        super().finish()

    def _expire(self) -> None:
        with contextlib.suppress(OSError):
            self.request.shutdown(socket.SHUT_RDWR)

    def do_GET(self) -> None:
        port = self.server.server_address[1]
        if self.headers.get("Host") not in (f"localhost:{port}", f"127.0.0.1:{port}"):
            self._refuse(400)
            return
        parts = self.requestline.split(" ")
        if len(parts) != 3 or any(len(part.split()) != 1 for part in parts):
            self._refuse(400)
            return
        path, _, query = parts[1].partition("?")
        if path != CALLBACK_PATH:
            self._refuse(404)
            return
        pairs = parse_qsl(query)
        params = dict(pairs)
        sent = params.get("state", "").encode()
        if len(params) != len(pairs) or not hmac.compare_digest(sent, self.server.state):
            self._refuse(400)
            return
        with self.server.lock:
            if self.server.params is not None:
                self._refuse(410)
                return
            self.server.params = params
            self.server.done.set()
        self.send_response(200)
        self._finish(_PAGE)

    def _refuse(self, status: int) -> None:
        self.send_response(status)
        self._finish(b"")

    def _finish(self, body: bytes) -> None:
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _not_allowed(self) -> None:
        self.send_response(405)
        self.send_header("Allow", "GET")
        self._finish(b"")

    def do_HEAD(self) -> None:
        self._not_allowed()

    def do_POST(self) -> None:
        self._not_allowed()

    def do_PUT(self) -> None:
        self._not_allowed()

    def do_DELETE(self) -> None:
        self._not_allowed()

    def do_PATCH(self) -> None:
        self._not_allowed()

    def do_OPTIONS(self) -> None:
        self._not_allowed()

    def log_message(self, format: str, *args: object) -> None:
        pass


class CallbackListener:
    """Binds 127.0.0.1 on entry and records the first /callback request that carries the state."""

    def __init__(self, port: int, state: str) -> None:
        self._port = port
        self._state = state
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def __enter__(self) -> "CallbackListener":
        try:
            server = _Server(self._port, self._state)
        except OSError as error:
            raise PortInUseError(f"port {self._port} is not available: {error.strerror}") from None
        self._server = server
        self._thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self._thread.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        assert self._server is not None
        assert self._thread is not None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def wait(self, timeout: float) -> dict[str, str] | None:
        """Return the callback's query parameters, or None when the wait times out."""
        assert self._server is not None
        if not self._server.done.wait(timeout):
            return None
        return self._server.params
