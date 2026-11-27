"""The real stack for the dashboard's end-to-end suite.

Starts DynamoDB Local and RustFS (or reuses RELAY_DYNAMODB_ENDPOINT and RELAY_S3_ENDPOINT), the
local identity provider, `relay-api serve`, and a static server for the built dashboard whose
config.json points at them. A small control server seeds runs through the real code paths and
adjusts the identity provider. Run from the repository root:

    uv run python dashboard/tests/real/harness.py
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[3]
for support in (
    "packages/cli/tests",
    "packages/store/tests/support",
    "packages/controller/tests/support",
    "packages/api/tests/support",
    "dashboard/tests/real",
):
    sys.path.insert(0, str(ROOT / support))

import services  # noqa: E402
from idp_fixture import CLIENT_ID, FakeIdp  # noqa: E402
from seed import Seeder  # noqa: E402

from relay_store.backend import cloud_backend  # noqa: E402

DIST = Path(os.environ.get("DASHBOARD_DIST", ROOT / "dashboard" / "dist"))
DASHBOARD_PORT = int(os.environ.get("E2E_DASHBOARD_PORT", "47173"))
API_PORT = int(os.environ.get("E2E_API_PORT", "47174"))
IDP_PORT = int(os.environ.get("E2E_IDP_PORT", "47175"))
CONTROL_PORT = int(os.environ.get("E2E_CONTROL_PORT", "47176"))
DASHBOARD_URL = f"http://localhost:{DASHBOARD_PORT}"
API_URL = f"http://localhost:{API_PORT}"
SCOPES = "openid email relay-api/runs:read relay-api/runs:write"
FILE = (
    r".*\.(js|mjs|css|map|json|txt|html|ico|png|jpg|jpeg|gif|svg|webp|avif|woff|woff2|ttf"
    r"|webmanifest|xml)$"
)
TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


def free_port() -> int:
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def csp(idp_url: str) -> str:
    """The policy infra/platform/dashboard.tf sends, with this run's origins."""
    return "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self'",
            "font-src 'self'",
            f"connect-src 'self' {API_URL} {idp_url}",
            "manifest-src 'self'",
            "worker-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors 'none'",
        ]
    )


class Stack:
    def __init__(self) -> None:
        self.services = services.start()
        self.table = f"relay-{uuid.uuid4().hex[:12]}"
        self.dynamodb = services.dynamodb_client(self.services.dynamodb)
        self.s3 = services.s3_client(self.services.s3)
        self.inputs_bucket = f"relay-inputs-{uuid.uuid4().hex[:12]}"
        self.evidence_bucket = f"relay-evidence-{uuid.uuid4().hex[:12]}"
        self.s3.create_bucket(Bucket=self.inputs_bucket)
        self.s3.create_bucket(Bucket=self.evidence_bucket)
        from relay_store.dynamo import create_table

        create_table(self.dynamodb, self.table)
        self.work = Path(os.environ.get("RELAY_WORK") or Path.home() / ".relay" / "e2e-work")
        self.work.mkdir(parents=True, exist_ok=True)
        self.work.chmod(0o700)
        backend = cloud_backend(
            self.table,
            self.inputs_bucket,
            self.evidence_bucket,
            self.work / uuid.uuid4().hex[:8],
            self.services.dynamodb,
            self.services.s3,
        )
        self.seeder = Seeder(backend, self.table, self.dynamodb)
        self.idp = FakeIdp(IDP_PORT)
        self.idp.__enter__()
        self.idp.allowed_origins = (DASHBOARD_URL,)
        self.clock = threading.Event()
        threading.Thread(target=self._follow_wall_clock, daemon=True).start()
        self.api: subprocess.Popen[bytes] | None = None
        self.shell_delay = 0.0
        self.lock = threading.Lock()
        self.state: dict[str, Any] = {"seeded": None, "ids": {}}

    def _follow_wall_clock(self) -> None:
        while not self.clock.wait(0.5):
            self.idp.clock.seconds = float(int(time.time()))

    def start_api(self) -> None:
        if self.api is not None and self.api.poll() is None:
            return
        env = {
            **os.environ,
            **services.credentials(),
            "RELAY_TABLE_NAME": self.table,
            "RELAY_INPUTS_BUCKET": self.inputs_bucket,
            "RELAY_EVIDENCE_BUCKET": self.evidence_bucket,
            "RELAY_AWS_ENDPOINT_DYNAMODB": self.services.dynamodb,
            "RELAY_AWS_ENDPOINT_S3": self.services.s3,
            "RELAY_WORK": str(self.work / "api"),
            "RELAY_AUTH_ISSUER": self.idp.issuer,
            "RELAY_API_CLIENT_IDS": CLIENT_ID,
            "RELAY_API_RESOURCE": "relay-api",
        }
        env.pop("RELAY_STORE", None)
        self.api = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "relay_api.main",
                "serve",
                "--port",
                str(API_PORT),
                "--allow-origin",
                DASHBOARD_URL,
            ],
            env=env,
        )
        deadline = time.monotonic() + 30
        while True:
            if self.api.poll() is not None:
                raise SystemExit("relay-api exited while starting")
            try:
                urllib.request.urlopen(f"{API_URL}/health", timeout=1)
            except urllib.error.HTTPError:
                return
            except OSError:
                if time.monotonic() > deadline:
                    raise SystemExit("relay-api did not start") from None
                time.sleep(0.2)

    def stop_api(self) -> None:
        if self.api is not None and self.api.poll() is None:
            self.api.terminate()
            self.api.wait(10)

    def idp_reset(self) -> None:
        idp = self.idp
        idp.authorize_mode = "ok"
        idp.expires_in = 3600
        idp.access_overrides = {}
        idp.revoke_status = 200
        idp.fail_status = None
        idp.token_requests.clear()
        idp.revoke_requests.clear()
        idp.logouts.clear()

    def seed(self, name: str) -> dict[str, Any]:
        with self.lock:
            seeder = self.seeder
            if name == "default" and self.state["seeded"] == "default":
                return {"ids": self.state["ids"]}
            seeder.reset()
            ids: dict[str, Any] = {}
            if name in ("default", "paged"):
                ids = seeder.default()
            if name == "paged":
                ids["archive"] = seeder.finished(60)
            if name == "long":
                ids = {"long": seeder.long(30)}
            if name == "long-large":
                ids = {"long": seeder.long(450)}
            self.state = {"seeded": name, "ids": ids}
            return {"ids": ids}

    def add_finished(self, count: int) -> dict[str, Any]:
        with self.lock:
            ids = self.seeder.add_finished(count)
            self.state = {"seeded": "mutated", "ids": self.state["ids"]}
            return {"ids": ids}

    def extend_long(self, events: int) -> dict[str, Any]:
        with self.lock:
            self.seeder.extend_long(events)
            self.state = {"seeded": "mutated", "ids": self.state["ids"]}
            return {}

    def close(self) -> None:
        self.stop_api()
        self.clock.set()
        self.idp.__exit__(None, None, None)
        self.seeder.close()
        self.services.stop()


def dashboard_handler(stack: Stack) -> type[BaseHTTPRequestHandler]:
    import re

    pattern = re.compile(FILE, re.IGNORECASE)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            parts = urlsplit(self.path)
            if parts.path == "/__delay":
                query = dict(parse_qsl(parts.query))
                stack.shell_delay = float(query.get("ms", "0")) / 1000
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_error(404)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/config.json":
                body = json.dumps(
                    {
                        "apiUrl": API_URL,
                        "authUrl": stack.idp.url,
                        "clientId": CLIENT_ID,
                        "scopes": SCOPES,
                    }
                ).encode()
                self._send(200, body, "application/json", "no-store")
                return
            shell = not pattern.match(path)
            if shell and stack.shell_delay:
                time.sleep(stack.shell_delay)
            relative = "index.html" if shell else path.lstrip("/")
            target = (DIST / relative).resolve()
            if not target.is_relative_to(DIST.resolve()) or not target.is_file():
                self.send_error(404)
                return
            cache = (
                "public, max-age=31536000, immutable"
                if relative.startswith("assets/")
                else "no-cache"
            )
            self._send(
                200,
                target.read_bytes(),
                TYPES.get(target.suffix, "application/octet-stream"),
                cache,
            )

        def _send(self, status: int, body: bytes, kind: str, cache: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Security-Policy", csp(stack.idp.url))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler


def control_handler(stack: Stack) -> type[BaseHTTPRequestHandler]:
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
                self._answer(
                    200, {"dashboard": DASHBOARD_URL, "api": API_URL, "auth": stack.idp.url}
                )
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
            if path == "/extend-long":
                return stack.extend_long(int(body["events"]))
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
            raise KeyError(path)

        def log_message(self, format: str, *args: object) -> None:
            pass

    return Handler


def serve(port: int, handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    if not (DIST / "index.html").is_file():
        print(f"{DIST} has no build; run npm run build in dashboard/ first", file=sys.stderr)
        return 2
    stack = Stack()
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    try:
        stack.start_api()
        serve(DASHBOARD_PORT, dashboard_handler(stack))
        serve(CONTROL_PORT, control_handler(stack))
        print(
            f"real stack ready: dashboard {DASHBOARD_URL} api {API_URL} auth {stack.idp.url} "
            f"control http://localhost:{CONTROL_PORT}",
            flush=True,
        )
        stopping.wait()
    finally:
        stack.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
