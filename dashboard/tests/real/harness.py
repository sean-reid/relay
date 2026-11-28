"""The real stack for the dashboard's end-to-end suite.

Starts DynamoDB Local and RustFS (or reuses RELAY_DYNAMODB_ENDPOINT and RELAY_S3_ENDPOINT), the
local identity provider, `relay-api serve`, and a static server for the built dashboard whose
config.json points at them. A small control server seeds runs through the real code paths and
adjusts the identity provider. Run from the repository root:

    uv run python dashboard/tests/real/harness.py
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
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
from idp_fixture import CLIENT_ID, SUB, FakeIdp, sign  # noqa: E402
from publisher import Publisher  # noqa: E402
from seed import Seeder  # noqa: E402

from relay_store.backend import cloud_backend  # noqa: E402

DIST = Path(os.environ.get("DASHBOARD_DIST", ROOT / "dashboard" / "dist"))
DASHBOARD_PORT = int(os.environ.get("E2E_DASHBOARD_PORT", "47173"))
API_PORT = int(os.environ.get("E2E_API_PORT", "47174"))
IDP_PORT = int(os.environ.get("E2E_IDP_PORT", "47175"))
CONTROL_PORT = int(os.environ.get("E2E_CONTROL_PORT", "47176"))
LOOPBACK = "127.0.0.1"
DASHBOARD_URL = f"http://localhost:{DASHBOARD_PORT}"
API_URL = f"http://localhost:{API_PORT}"
MONTH_LIMIT = "5.00"
CACHED = ("default", "spend", "unusable")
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


def require_free_ports(*ports: int) -> None:
    for port in ports:
        with socket.socket() as probe:
            try:
                probe.bind((LOOPBACK, port))
            except OSError:
                raise SystemExit(
                    f"port {port} is in use; stop whatever holds it, or set the E2E_*_PORT variables"
                ) from None


def lan_address() -> str | None:
    """This machine's address on its network, or None when it has none (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))
            address = str(probe.getsockname()[0])
        except OSError:
            return None
    return None if address.startswith("127.") else address


def require_loopback_only(ports: dict[str, int]) -> None:
    """Fail unless every listener this harness opened refuses connections made to the LAN address."""
    address = lan_address()
    if address is None:
        return
    for name, port in ports.items():
        with socket.socket() as probe:
            probe.settimeout(1)
            if probe.connect_ex((address, port)) == 0:
                raise SystemExit(
                    f"the {name} listener on port {port} accepts non-loopback connections"
                )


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
        self.services: services.Services | None = None
        self.api: subprocess.Popen[bytes] | None = None
        self.idp: FakeIdp | None = None
        self.seeder: Seeder | None = None
        self.publisher: Publisher | None = None
        self.work: Path | None = None
        self.clock = threading.Event()
        self.shell_delay = 0.0
        self.shell_served = 0
        self.month_limit: str | None = MONTH_LIMIT
        self.lock = threading.Lock()
        self.state: dict[str, Any] = {"seeded": None, "ids": {}}
        self.servers: list[ThreadingHTTPServer] = []
        try:
            self._build()
        except BaseException:
            self.close()
            raise

    def _build(self) -> None:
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
        self.work = Path(
            tempfile.mkdtemp(prefix="relay-e2e-work-", dir=os.environ.get("RELAY_WORK"))
        )
        backend = cloud_backend(
            self.table,
            self.inputs_bucket,
            self.evidence_bucket,
            self.work / "worker",
            self.services.dynamodb,
            self.services.s3,
        )
        self.seeder = Seeder(backend, self.table, self.dynamodb)
        self.publisher = Publisher(backend, self.seeder.repo.root, self.work)
        self.idp = FakeIdp(IDP_PORT)
        self.idp.__enter__()
        self.idp.allowed_origins = (DASHBOARD_URL,)
        self.idp.refresh_id_token = True
        threading.Thread(target=self._follow_wall_clock, daemon=True).start()

    def _follow_wall_clock(self) -> None:
        assert self.idp is not None
        while not self.clock.wait(0.5):
            self.idp.clock.seconds = float(int(time.time()))

    def _api_environment(self) -> dict[str, str]:
        """Only what the API needs: nothing inherited that names AWS, the local endpoints forced."""
        assert self.services is not None
        assert self.idp is not None
        assert self.work is not None
        inherited = {
            name: os.environ[name]
            for name in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT")
            if name in os.environ
        }
        return {
            **inherited,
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
            **({"RELAY_MONTH_LIMIT_USD": self.month_limit} if self.month_limit else {}),
        }

    def _answers_as_this_stack(self) -> bool:
        """An authenticated read that only this stack's API, with this provider's key, answers."""
        assert self.idp is not None
        now = int(self.idp.clock.seconds)
        token = sign(
            {
                "iss": self.idp.issuer,
                "sub": SUB,
                "iat": now,
                "exp": now + 300,
                "token_use": "access",
                "client_id": CLIENT_ID,
                "scope": SCOPES,
            }
        )
        request = urllib.request.Request(
            f"{API_URL}/runs?limit=1", headers={"Authorization": f"Bearer {token}"}
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as answer:
                body = json.loads(answer.read())
        except (OSError, ValueError):
            return False
        return isinstance(body, dict) and set(body) == {"items", "next"}

    def start_api(self) -> None:
        if self.api is not None and self.api.poll() is None:
            return
        self.api = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "relay_api.main",
                "serve",
                "--host",
                LOOPBACK,
                "--port",
                str(API_PORT),
                "--allow-origin",
                DASHBOARD_URL,
            ],
            env=self._api_environment(),
        )
        deadline = time.monotonic() + 30
        while not self._answers_as_this_stack():
            if self.api.poll() is not None:
                raise SystemExit("relay-api exited while starting")
            if time.monotonic() > deadline:
                raise SystemExit("relay-api did not answer an authenticated read in 30 seconds")
            time.sleep(0.2)

    def stop_api(self) -> None:
        api = self.api
        if api is None or api.poll() is not None:
            return
        api.terminate()
        try:
            api.wait(10)
        except subprocess.TimeoutExpired:
            api.kill()
            api.wait(10)

    def set_month_limit(self, limit: str | None) -> None:
        """Restart the API with RELAY_MONTH_LIMIT_USD set to `limit`, or unset with None."""
        if limit == self.month_limit:
            return
        self.stop_api()
        self.month_limit = limit
        self.start_api()

    def idp_reset(self) -> None:
        assert self.idp is not None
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
        assert self.seeder is not None
        with self.lock:
            seeder = self.seeder
            if name in CACHED and self.state["seeded"] == name:
                return {"ids": self.state["ids"]}
            seeder.reset()
            assert self.publisher is not None
            self.publisher.reset()
            ids: dict[str, Any] = {}
            if name in ("default", "paged", "spend", "decisions", "unusable", "publish"):
                ids = seeder.default()
            if name == "paged":
                ids["archive"] = seeder.finished(60)
            if name in ("spend", "decisions", "unusable"):
                ids |= seeder.spend()
            if name == "decisions":
                ids["bulk"] = seeder.bulk(25)
            if name == "unusable":
                seeder.damaged()
            if name == "questions":
                ids = seeder.questions()
            if name == "questions-many":
                ids = seeder.many_questions()
            if name == "wide":
                ids = {"wide": seeder.wide()}
            if name == "long":
                ids = {"long": seeder.long(30)}
            if name == "long-large":
                ids = {"long": seeder.long(450)}
            self.state = {"seeded": name, "ids": ids}
            return {"ids": ids}

    def add_finished(self, count: int) -> dict[str, Any]:
        assert self.seeder is not None
        with self.lock:
            ids = self.seeder.add_finished(count)
            self.state = {"seeded": "mutated", "ids": self.state["ids"]}
            return {"ids": ids}

    def extend_long(self, events: int) -> dict[str, Any]:
        assert self.seeder is not None
        with self.lock:
            self.seeder.extend_long(events)
            self.state = {"seeded": "mutated", "ids": self.state["ids"]}
            return {}

    def close(self) -> None:
        """Every step runs even when an earlier one fails."""
        steps: list[Any] = [
            *(server.shutdown for server in self.servers),
            *(server.server_close for server in self.servers),
            self.stop_api,
            self.clock.set,
            lambda: self.idp and self.idp.__exit__(None, None, None),
            lambda: self.publisher and self.publisher.close(),
            lambda: self.seeder and self.seeder.close(),
            lambda: self.work and shutil.rmtree(self.work, ignore_errors=True),
            lambda: self.services and self.services.stop(),
        ]
        for step in steps:
            try:
                step()
            except BaseException as error:
                print(f"cleanup step failed: {error!r}", file=sys.stderr, flush=True)


def dashboard_handler(stack: Stack) -> type[BaseHTTPRequestHandler]:
    import re

    pattern = re.compile(FILE, re.IGNORECASE)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            parts = urlsplit(self.path)
            if parts.path == "/__delay":
                query = dict(parse_qsl(parts.query))
                stack.shell_delay = float(query.get("ms", "0")) / 1000
                stack.shell_served = 0
                self._send(200, b"{}", "application/json", "no-store")
                return
            self.send_error(404)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == "/__delay":
                body = json.dumps({"served": stack.shell_served}).encode()
                self._send(200, body, "application/json", "no-store")
                return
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
                stack.shell_served += 1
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
            if path == "/answer":
                assert stack.seeder is not None
                stack.seeder.answer(str(body["run"]), str(body["question"]), str(body["text"]))
                return {}
            if path == "/damage":
                assert stack.seeder is not None
                stack.seeder.damage(str(body["run"]), str(body["question"]))
                return {}
            if path == "/work":
                assert stack.seeder is not None
                return {"state": stack.seeder.work(str(body["run"]))}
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


def serve(stack: Stack, port: int, handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((LOOPBACK, port), handler)
    stack.servers.append(server)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Stopped(BaseException):
    pass


def main() -> int:
    if not (DIST / "index.html").is_file():
        print(f"{DIST} has no build; run npm run build in dashboard/ first", file=sys.stderr)
        return 2

    def stop(signum: int, frame: Any) -> None:
        raise Stopped

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    require_free_ports(DASHBOARD_PORT, API_PORT, IDP_PORT, CONTROL_PORT)
    stack: Stack | None = None
    try:
        stack = Stack()
        stack.start_api()
        serve(stack, DASHBOARD_PORT, dashboard_handler(stack))
        serve(stack, CONTROL_PORT, control_handler(stack))
        for server in stack.servers:
            if server.server_address[0] != LOOPBACK:
                raise SystemExit(f"a harness listener is bound to {server.server_address[0]}")
        require_loopback_only(
            {
                "dashboard": DASHBOARD_PORT,
                "control": CONTROL_PORT,
                "identity provider": IDP_PORT,
                "api": API_PORT,
            }
        )
        print(
            f"real stack ready: dashboard {DASHBOARD_URL} api {API_URL} auth {stack.idp.url} "
            f"control http://localhost:{CONTROL_PORT}",
            flush=True,
        )
        threading.Event().wait()
    except Stopped:
        pass
    finally:
        if stack is not None:
            stack.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
