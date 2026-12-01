"""The control server's routes: seeding, the publisher, the identity provider and the API process."""

import json
import sys
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler
from typing import Any
from urllib.parse import urlsplit

import question_controls
import worker_state

from relay_domain.events import Actor, ActorKind

MONTH_LIMIT = Actor(kind=ActorKind.CONTROLLER, id="month-limit")


def control_handler(stack: Any, ready: dict[str, str]) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: Any) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/ready":
                self._answer(200, ready)
            elif path == "/idp":
                idp = stack.idp
                self._answer(
                    200,
                    {
                        "tokenRequests": [r.get("grant_type") for r in idp.token_requests],
                        "revoked": [r.get("token") for r in idp.revoke_requests],
                        "logouts": [q.get("logout_uri") for q in idp.logouts],
                    },
                )
            else:
                self._answer(404, {})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            body: dict[str, Any] = json.loads(raw) if raw else {}
            path = urlsplit(self.path).path
            try:
                self._answer(200, self._route(path, body))
            except KeyError:
                self._answer(404, {})
            except Exception as error:
                print(f"control {path} failed: {error!r}", file=sys.stderr, flush=True)
                self._answer(500, {"error": repr(error)})

        def _route(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
            if path == "/seed":
                return stack.seed(str(body["scenario"]))
            if path == "/add-finished":
                return stack.add_finished(int(body["count"]))
            if path == "/hold-month":
                assert stack.seeder is not None
                stack.seeder.backend.control.set_store(True, MONTH_LIMIT, datetime.now(UTC))
                return {}
            if path == "/extend-long":
                return stack.extend_long(int(body["events"]))
            asked = question_controls.route(stack.seeder, path, body)
            if asked is not None:
                return asked
            worker = worker_state.route(stack.seeder, path, body)
            if worker is not None:
                return worker
            if path == "/publisher/act":
                assert stack.publisher is not None
                return stack.publisher.act()
            if path == "/publisher/take":
                assert stack.publisher is not None
                stack.publisher.take(str(body["run"]))
                return {}
            if path == "/publisher/release":
                assert stack.publisher is not None
                stack.publisher.release(str(body["run"]))
                return {}
            if path == "/publisher/move":
                assert stack.publisher is not None
                stack.publisher.move(str(body["run"]), str(body["state"]))
                return {}
            if path == "/publisher/apply":
                assert stack.publisher is not None
                return {"state": stack.publisher.apply(str(body["run"]))}
            if path == "/publisher/reverify":
                assert stack.publisher is not None
                stack.publisher.reverify(str(body["run"]))
                return {}
            if path == "/idp/reset":
                stack.idp_reset()
                return {}
            if path == "/idp":
                idp = stack.idp
                for name in ("authorize_mode", "expires_in", "access_overrides", "revoke_status"):
                    if name in body:
                        setattr(idp, name, body[name])
                return {}
            if path == "/api/stop":
                stack.stop_api()
                return {}
            if path == "/api/start":
                stack.start_api()
                return {}
            if path == "/api/limit":
                stack.set_month_limit(body.get("limit"))
                return {}
            raise KeyError(path)

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler
