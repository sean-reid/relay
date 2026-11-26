"""One-shot loopback HTTP listener that receives the OAuth redirect."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from urllib.parse import parse_qsl, urlsplit

CALLBACK_PATH = "/callback"
_PAGE = (
    b"<!doctype html><title>agentctl</title><p>You can close this tab and return to the terminal.\n"
)


class PortInUseError(OSError):
    """The callback port could not be bound."""


class _Server(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True

    def __init__(self, port: int) -> None:
        super().__init__(("127.0.0.1", port), _Handler)
        self.params: dict[str, str] | None = None
        self.done = threading.Event()


class _Handler(BaseHTTPRequestHandler):
    timeout = 5
    server: _Server

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path != CALLBACK_PATH:
            self.send_error(404)
            return
        if self.server.params is None:
            self.server.params = dict(parse_qsl(parts.query))
            self.server.done.set()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(_PAGE)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(_PAGE)

    def log_message(self, format: str, *args: object) -> None:
        pass


class CallbackListener:
    """Binds 127.0.0.1 on entry and records the first request to /callback."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    def __enter__(self) -> "CallbackListener":
        try:
            server = _Server(self._port)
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
