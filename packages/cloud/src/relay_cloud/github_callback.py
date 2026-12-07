"""The loopback page that sends the manifest to GitHub and takes the one code that comes back.

It listens on 127.0.0.1 only and answers only its own Host. It takes one callback with the right
state, compared in constant time, and answers everything else with an error. It logs nothing, so
no query string reaches a log.
"""

import hmac
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from relay_cloud.github_manifest import (
    STYLE_HASH,
    another_page,
    done_page,
    form_action,
    manifest,
    start_page,
)

CODE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
REQUEST_SECONDS = 10
POLL_SECONDS = 0.2


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    shared: "Callback"


class Callback:
    """Start it, show `address`, `wait` for the code, then `close`."""

    def __init__(self, web: str, name: str, organization: str | None, settings: str) -> None:
        self.state = secrets.token_urlsafe(32)
        self._web = web
        self._name = name
        self._organization = organization
        self._settings = settings
        self.extra = 0
        self._lock = threading.Lock()
        self._code: str | None = None
        self._taken = False
        self._closed = False
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.shared = self
        self.port = int(self._server.server_address[1])
        self.address = f"http://127.0.0.1:{self.port}/"
        self.host = f"127.0.0.1:{self.port}"
        self._arrived = threading.Event()
        self._thread = threading.Thread(
            target=self._server.serve_forever, args=(POLL_SECONDS,), daemon=True
        )
        self._thread.start()

    def csp(self) -> str:
        return (
            f"default-src 'none'; style-src '{STYLE_HASH}'; form-action {self._web}; "
            "base-uri 'none'; frame-ancestors 'none'"
        )

    def start_page(self) -> str:
        document = manifest(self._name, f"{self.address}callback")
        return start_page(form_action(self._web, self._organization, self.state), document)

    def another(self) -> str:
        return another_page(self._settings)

    def offer(self, code: str, state: str) -> str:
        """`kept` for the first callback with the right state, `extra` for a later one, and
        `bad` for anything else."""
        if not hmac.compare_digest(state.encode(), self.state.encode()):
            return "bad"
        if not CODE.match(code):
            return "bad"
        with self._lock:
            if self._taken:
                self.extra += 1
                return "extra"
            self._taken = True
            self._code = code
        self._arrived.set()
        return "kept"

    @property
    def arrived(self) -> bool:
        return self._arrived.is_set()

    def wait(self, seconds: float) -> str | None:
        """The code, or None when `seconds` pass first. Ctrl-C reaches the caller as usual."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self._arrived.wait(POLL_SECONDS):
                break
        with self._lock:
            code, self._code = self._code, None
        return code

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = REQUEST_SECONDS
    server_version = "relay"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: str, kind: str = "text/html; charset=utf-8") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", self.server.shared.csp())
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()

    def _refuse(self, status: int) -> None:
        self._send(status, f"{status}\n", "text/plain; charset=utf-8")

    def do_GET(self) -> None:
        shared = self.server.shared
        if self.headers.get("Host") != shared.host:
            self._refuse(400)
            return
        parts = urlsplit(self.path)
        if parts.path == "/" and not parts.query:
            self._send(200, shared.start_page())
        elif parts.path == "/callback":
            query = parse_qs(parts.query)
            code = query.get("code", [""])[0]
            state = query.get("state", [""])[0]
            verdict = shared.offer(code, state)
            if verdict == "bad":
                self._refuse(400)
            else:
                self._redirect("/done" if verdict == "kept" else "/another")
        elif parts.path == "/done" and not parts.query:
            self._send(200, done_page())
        elif parts.path == "/another" and not parts.query:
            self._send(200, shared.another())
        else:
            self._refuse(404)

    def _other(self) -> None:
        self._refuse(405)

    do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _other  # noqa: N815
