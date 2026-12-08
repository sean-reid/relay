"""A server on loopback that answers the three calls `status` makes of the control API: GET /health
needs no sign-in, GET /worker and GET /budget need the bearer token it is given. It records every
request, so a test can say that nothing but those reads arrived."""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

BEARER = "stand-in-access-token"


class Api:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str, str | None]] = []
        self.reset()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                token = self.headers.get("Authorization")
                owner.asked.append((self.command, self.path, token))
                if self.path in owner.drop:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    return
                if self.path == "/oauth2/token":
                    self._send(owner.token_status, owner.token_body)
                    return
                if self.path == "/health":
                    self._send(200, {"version": owner.version})
                    return
                if self.command != "GET":
                    self._send(405, {"error": {"code": "method", "message": "no"}})
                    return
                if token != f"Bearer {BEARER}":
                    self._send(401, {"error": {"code": "unauthorized", "message": "no"}})
                    return
                if self.path in owner.refuse:
                    self._send(owner.refuse[self.path], {"error": {"code": "x", "message": "x"}})
                    return
                found = {"/worker": owner.worker, "/budget": owner.budget}.get(self.path)
                if found is None:
                    self._send(404, {"error": {"code": "not_found", "message": "no"}})
                    return
                self._send(200, found)

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _answer  # noqa: N815

            def _send(self, code: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reset(self) -> None:
        """What the API says and does, as it is for an install that is doing well."""
        self.version = "0.14.2"
        self.worker: dict[str, Any] = {
            "state": "asleep",
            "since": "2026-12-07T04:40:00Z",
            "reason": "idle",
        }
        self.budget: dict[str, Any] = {
            "month": "2026-12",
            "limit_usd": "5",
            "settled_usd": "1.20",
            "held_usd": "0.40",
            "attempts": 3,
            "unusable": 0,
        }
        self.refuse: dict[str, int] = {}
        self.drop: set[str] = set()
        self.token_status = 400
        self.token_body: dict[str, Any] = {"error": "invalid_grant"}
        self.asked.clear()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def writes(self) -> list[tuple[str, str, str | None]]:
        return [call for call in self.asked if call[0] != "GET"]
