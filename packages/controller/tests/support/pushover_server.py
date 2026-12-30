import contextlib
import gzip
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest


@dataclass
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    form: dict[str, str]
    raw: str = ""


@dataclass
class Reply:
    status: int = 200
    body: str = '{"status":1,"request":"abc"}'
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0
    drip: float = 0.0
    gzip: bool = False


@dataclass
class Server:
    base_url: str
    seen: list[Seen]
    reply: Reply = field(default_factory=Reply)


@pytest.fixture
def pushover() -> Iterator[Server]:
    """A local HTTP server standing in for Pushover. Set `reply` to choose what it answers."""
    with serving() as server:
        yield server


@contextlib.contextmanager
def serving() -> Iterator[Server]:
    """A local HTTP server that keeps every request and answers each with `reply`."""
    server = Server("", [])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
            form = {name: values[0] for name, values in parse_qs(raw).items()}
            headers = {k.lower(): v for k, v in self.headers.items()}
            seen = Seen("POST", self.path, headers, form, raw)
            server.seen.append(seen)
            reply = server.reply
            time.sleep(reply.delay)
            body = gzip.compress(reply.body.encode()) if reply.gzip else reply.body.encode()
            if reply.drip:
                self.drip(reply)
                return
            try:
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                if reply.gzip:
                    self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def drip(self, reply: Reply) -> None:
            """Promise a long body and send it one byte at a time."""
            try:
                self.send_response(reply.status)
                self.send_header("Content-Length", "100000")
                self.end_headers()
                for _ in range(100000):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(reply.drip)
            except OSError:
                pass

        def do_GET(self) -> None:
            server.seen.append(Seen("GET", self.path, {}, {}))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    server.base_url = f"http://127.0.0.1:{httpd.server_port}"
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield server
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()
