"""A GitHub on loopback: the manifest form, the code exchange, and the App API.

The App's token is a real RS256 JWT checked against the public half of the key it handed out, so
a key that is wrong, or was replaced, is refused the way GitHub refuses it.
"""

import base64
import json
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa


@dataclass
class App:
    app_id: int
    name: str
    slug: str
    owner: str
    private: rsa.RSAPrivateKey
    pem: str
    client_secret: str = field(default_factory=lambda: "cs_" + secrets.token_hex(16))
    webhook_secret: str = field(default_factory=lambda: "whs_" + secrets.token_hex(16))
    installations: list[dict[str, Any]] = field(default_factory=list)


def _pem(private: rsa.RSAPrivateKey) -> str:
    return private.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ).decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FakeGitHub:
    def __init__(self) -> None:
        self.apps: dict[int, App] = {}
        self.taken: set[str] = set()
        self.codes: dict[str, App] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.refuse_codes = False
        self.garble = False
        self.conversion_status: int | None = None
        self.hide_new_app = 0
        self.hide_after: int | None = None
        self.refuse_revoke = False
        self.revoked: list[str] = []
        self.confirm = False
        self.fail_status: int | None = None
        self.manifests: list[dict[str, Any]] = []
        self.tokens: dict[str, int] = {}
        self.token_requests: list[dict[str, Any]] = []
        self.conversions = 0
        self.requests: list[str] = []
        self.hold_conversion = threading.Event()
        self.hold_conversion.set()
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.fake = self  # type: ignore[attr-defined]
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def make_app(self, name: str, owner: str = "owner") -> App:
        private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        app = App(100 + len(self.apps), name, slug, owner, private, _pem(private))
        self.apps[app.app_id] = app
        self.taken.add(name)
        return app

    def rotate_key(self, app: App) -> None:
        app.private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        app.pem = _pem(app.private)

    def install(
        self,
        app: App,
        account: str,
        repositories: list[str],
        *,
        permissions: dict[str, str] | None = None,
        selection: str = "selected",
        suspended: bool = False,
        kind: str = "User",
    ) -> None:
        app.installations.append(
            {
                "id": 9000 + len(app.installations),
                "account": account,
                "repos": repositories,
                "permissions": permissions
                or {"contents": "write", "pull_requests": "write", "metadata": "read"},
                "selection": selection,
                "suspended": suspended,
                "type": kind,
            }
        )

    def secrets_handed_out(self) -> list[str]:
        values: list[str] = []
        for app in self.apps.values():
            body = [line for line in app.pem.splitlines() if "-----" not in line]
            values += [*body, app.client_secret, app.webhook_secret]
        return values

    def authenticate(self, header: str) -> App | None:
        """The App a JWT proves, or None."""
        token = header.removeprefix("Bearer ").strip()
        parts = token.split(".")
        if len(parts) != 3:
            return None
        try:
            head = json.loads(_unb64(parts[0]))
            claims = json.loads(_unb64(parts[1]))
            app = self.apps[int(claims["iss"])]
            if (
                head.get("alg") != "RS256"
                or claims["exp"] < time.time()
                or claims["iat"] > time.time()
            ):
                return None
            app.private.public_key().verify(
                _unb64(parts[2]),
                f"{parts[0]}.{parts[1]}".encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
        except (ValueError, KeyError, TypeError, InvalidSignature):
            return None
        return app


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    @property
    def fake(self) -> FakeGitHub:
        return self.server.fake  # type: ignore[attr-defined,no-any-return]

    def _json(self, status: int, body: Any) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _app(self) -> App | None:
        if self.fake.fail_status is not None:
            self._json(self.fake.fail_status, {"message": "unavailable"})
            return None
        app = self.fake.authenticate(self.headers.get("Authorization", ""))
        if app is None:
            self._json(401, {"message": "A JSON web token could not be decoded"})
        return app

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def do_POST(self) -> None:
        fake = self.fake
        parts = urlsplit(self.path)
        fake.requests.append(f"POST {parts.path}")
        if parts.path.endswith("/settings/apps/new"):
            form = parse_qs(self._body().decode())
            manifest = json.loads(form["manifest"][0])
            state = parse_qs(parts.query).get("state", [""])[0]
            fake.manifests.append(manifest)
            name = manifest.get("name", "")
            while name in fake.taken:
                name += "-2"
            app = fake.make_app(
                name, parts.path.split("/")[2] if "organizations" in parts.path else "owner"
            )
            code = secrets.token_hex(10)
            fake.codes[code] = app
            target = f"{manifest['redirect_url']}?code={code}&state={state}"
            if fake.confirm:
                fake.pending[code] = {"target": target}
                page = (
                    f"<form method=post action='{fake.url}/settings/apps/confirm/{code}'>"
                    "<button>Create GitHub App</button></form>"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)
            else:
                self._redirect(target)
        elif match := re.fullmatch(r"/settings/apps/confirm/([^/]+)", parts.path):
            self._redirect(fake.pending[match.group(1)]["target"])
        elif match := re.fullmatch(r"/app-manifests/([^/]+)/conversions", parts.path):
            fake.conversions += 1
            fake.hold_conversion.wait(30)
            made = fake.codes.pop(match.group(1), None)
            if fake.conversion_status is not None:
                self._json(fake.conversion_status, {"message": "no"})
                return
            if made is None or fake.refuse_codes:
                self._json(404, {"message": "Not Found"})
                return
            if fake.garble:
                raw = b"not json"
                self.send_response(201)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return
            self._json(
                201,
                {
                    "id": made.app_id,
                    "slug": made.slug,
                    "name": made.name,
                    "owner": {"login": made.owner},
                    "pem": made.pem,
                    "client_id": "Iv1.abc",
                    "client_secret": made.client_secret,
                    "webhook_secret": made.webhook_secret,
                },
            )
        elif match := re.fullmatch(r"/app/installations/(\d+)/access_tokens", parts.path):
            if self._app() is None:
                return
            body = self._body()
            fake.token_requests.append(json.loads(body) if body else {})
            token = "ghs_" + secrets.token_hex(12)
            fake.tokens[token] = int(match.group(1))
            self._json(201, {"token": token, "expires_at": "2099-01-01T00:00:00Z"})
        else:
            self._json(404, {"message": "Not Found"})

    def do_DELETE(self) -> None:
        fake = self.fake
        fake.requests.append(f"DELETE {urlsplit(self.path).path}")
        token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if fake.refuse_revoke:
            self._json(500, {"message": "no"})
        elif urlsplit(self.path).path == "/installation/token" and token in fake.tokens:
            fake.revoked.append(token)
            del fake.tokens[token]
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(404, {"message": "Not Found"})

    def do_GET(self) -> None:
        fake = self.fake
        parts = urlsplit(self.path)
        fake.requests.append(f"GET {parts.path}")
        if parts.path == "/app":
            app = self._app()
            if app and fake.hide_after is not None and app.app_id > fake.hide_after:
                self._json(404, {"message": "Not Found"})
            elif app and fake.hide_new_app > 0:
                fake.hide_new_app -= 1
                self._json(404, {"message": "Not Found"})
            elif app:
                self._json(
                    200,
                    {
                        "id": app.app_id,
                        "name": app.name,
                        "slug": app.slug,
                        "owner": {"login": app.owner, "type": "User"},
                    },
                )
        elif parts.path == "/app/installations":
            app = self._app()
            if app:
                query = parse_qs(parts.query)
                size = int(query.get("per_page", ["30"])[0])
                page = int(query.get("page", ["1"])[0])
                chosen = app.installations[(page - 1) * size : page * size]
                self._json(
                    200,
                    [
                        {
                            "id": i["id"],
                            "account": {"login": i["account"], "type": i["type"]},
                            "suspended_at": "2026-01-01T00:00:00Z" if i["suspended"] else None,
                            "permissions": i["permissions"],
                            "repository_selection": i["selection"],
                        }
                        for i in chosen
                    ],
                )
        elif match := re.fullmatch(r"/repos/([^/]+)/([^/]+)/installation", parts.path):
            app = self._app()
            if app:
                found = [
                    i
                    for i in app.installations
                    if f"{match.group(1)}/{match.group(2)}" in i["repos"]
                ]
                self._json(200, {"id": found[0]["id"]}) if found else self._json(404, {})
        elif parts.path == "/installation/repositories":
            token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            installation = fake.tokens.get(token)
            if installation is None:
                self._json(401, {"message": "Bad credentials"})
                return
            names = next(
                i["repos"]
                for a in fake.apps.values()
                for i in a.installations
                if i["id"] == installation
            )
            query = parse_qs(parts.query)
            size = int(query.get("per_page", ["30"])[0])
            page = int(query.get("page", ["1"])[0])
            chosen = names[(page - 1) * size : page * size]
            self._json(
                200,
                {"total_count": len(names), "repositories": [{"full_name": n} for n in chosen]},
            )
        elif re.fullmatch(r"/apps/[^/]+/installations/new", parts.path):
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self._json(404, {"message": "Not Found"})
