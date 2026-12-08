"""A server on loopback that answers the API's /health as the function does: 200 and JSON holding a
version, or whatever status it is told to give, so the health check and the rollback after a failed
one run for real."""

import json
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class Health:
    def __init__(self) -> None:
        self.status = 200
        self.asked = 0
        self.on_ask: Callable[[], None] | None = None
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                owner.asked += 1
                if owner.on_ask is not None:
                    owner.on_ask()
                body = json.dumps({"version": "test"} if owner.status == 200 else {}).encode()
                self.send_response(owner.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/health"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
