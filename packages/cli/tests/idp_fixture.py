"""A local stand-in for a hosted UI's OAuth endpoints."""

import base64
import gzip
import hashlib
import json
import re
import secrets
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

CLIENT_ID = "cli-client-123"
EMAIL = "owner@example.com"
SUB = "11111111-2222-3333-4444-555555555555"


KID = "key-1"
SIGNING_KEY = rsa.generate_private_key(65537, 2048)
OTHER_KEY = rsa.generate_private_key(65537, 2048)
DROP: Any = object()


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(
    claims: dict[str, Any],
    *,
    key: rsa.RSAPrivateKey = SIGNING_KEY,
    header: dict[str, Any] | None = None,
) -> str:
    head = {"alg": "RS256", "typ": "JWT", "kid": KID, **(header or {})}
    head = {name: value for name, value in head.items() if value is not DROP}
    body = {name: value for name, value in claims.items() if value is not DROP}
    signing_input = f"{b64(json.dumps(head).encode())}.{b64(json.dumps(body).encode())}"
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{b64(signature)}"


def jwks(
    keys: dict[str, rsa.RSAPrivateKey], overrides: dict[str, Any] | None = None
) -> dict[str, Any]:
    entries = []
    for kid, key in keys.items():
        numbers = key.public_key().public_numbers()
        entries.append(
            {
                "kty": "RSA",
                "kid": kid,
                "use": "sig",
                "alg": "RS256",
                "n": b64(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
                "e": b64(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
                **(overrides or {}),
            }
        )
        entries[-1] = {k: v for k, v in entries[-1].items() if v is not DROP}
    return {"keys": entries}


class Clock:
    """A frozen clock that starts at the wall time and moves only when advanced."""

    def __init__(self) -> None:
        self.seconds = float(int(time.time()))

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


class FakeIdp:
    """Serves the OAuth endpoints and a JWKS on a free loopback port, signing real RS256 tokens."""

    def __init__(self, port: int = 0) -> None:
        self.clock = Clock()
        self.authorize_mode = "ok"
        self.refuse_token = False
        self.omit_access_token = False
        self.omit_id_token = False
        self.nonce_override: str | None = None
        self.rotate_refresh = False
        self.expires_in = 3600
        self.fail_status: int | None = None
        self.fail_error: Any = "server_error"
        self.revoke_status = 200
        self.redirect_token = False
        self.followed: list[str] = []
        self.access_overrides: dict[str, Any] = {}
        self.id_overrides: dict[str, Any] = {}
        self.header_overrides: dict[str, Any] = {}
        self.signing_key = SIGNING_KEY
        self.published_keys = {KID: SIGNING_KEY}
        self.jwks_status = 200
        self.jwks_requests = 0
        self.jwks_entry_overrides: dict[str, Any] = {}
        self.redirect_jwks = False
        self.flood_jwks = 0
        self.flood_token = 0
        self.flooded = 0
        self.jwks_raw: bytes | None = None
        self.gzip_jwks = False
        self.drip_jwks = 0.0
        self.revoke_raw: bytes | None = None
        self.expires_in_raw: str | None = None
        self.allowed_origins: tuple[str, ...] = ()
        self.refresh_id_token = False
        self.logouts: list[dict[str, str]] = []
        self.authorize_queries: list[dict[str, str]] = []
        self.token_requests: list[dict[str, str]] = []
        self.revoke_requests: list[dict[str, str]] = []
        self.issued: list[str] = []
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh_tokens: dict[str, str] = {}
        self.refresh_scopes: dict[str, str] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def __enter__(self) -> "FakeIdp":
        self._thread.start()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.clock.seconds, UTC)

    @property
    def issuer(self) -> str:
        return f"{self.url}/pool"

    def grant_refresh(self, refresh_token: str, scope: str | None = None) -> None:
        self.refresh_tokens[refresh_token] = CLIENT_ID
        if scope is not None:
            self.refresh_scopes[refresh_token] = scope

    def _issue(
        self,
        nonce: str | None,
        *,
        refresh: str | None,
        scope: str | None = None,
        identity: bool = False,
    ) -> dict[str, Any]:
        now = int(self.clock.seconds)
        base = {"iss": self.issuer, "sub": SUB, "iat": now, "exp": now + self.expires_in}
        access_claims = {
            **base,
            "token_use": "access",
            "client_id": CLIENT_ID,
            "jti": secrets.token_hex(8),
            **({"scope": scope} if scope is not None else {}),
            **self.access_overrides,
        }
        access = sign(access_claims, key=self.signing_key, header=self.header_overrides)
        body: dict[str, Any] = {"access_token": access, "token_type": "Bearer"}
        body["expires_in"] = self.expires_in
        self.issued.append(access)
        if nonce is not None or identity:
            claims = {
                **base,
                "token_use": "id",
                "aud": CLIENT_ID,
                "email": EMAIL,
                **({"nonce": nonce} if nonce is not None else {}),
                **self.id_overrides,
            }
            body["id_token"] = sign(claims, key=self.signing_key, header=self.header_overrides)
            self.issued.append(body["id_token"])
        if refresh is not None:
            body["refresh_token"] = refresh
            self.issued.append(refresh)
        if self.omit_access_token:
            del body["access_token"]
        if self.omit_id_token:
            body.pop("id_token", None)
        return body

    def _authorize(self, query: dict[str, str]) -> str:
        self.authorize_queries.append(query)
        target = query["redirect_uri"]
        state = query["state"]
        if self.authorize_mode == "error":
            params = {"error": "access_denied", "error_description": "the owner said no"}
            params["state"] = state
        elif self.authorize_mode == "wrong_state":
            params = {"code": "unused", "state": "not-the-state"}
        elif self.authorize_mode == "no_code":
            params = {"state": state}
        else:
            code = secrets.token_urlsafe(24)
            self.codes[code] = query
            params = {"code": code, "state": state}
        return f"{target}?{urlencode(params)}"

    def _token(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        self.token_requests.append(form)
        if self.fail_status is not None:
            return self.fail_status, {"error": self.fail_error}
        if self.refuse_token:
            return 400, {"error": "invalid_grant"}
        if form.get("grant_type") == "refresh_token":
            known = self.refresh_tokens.get(form.get("refresh_token", ""))
            if known is None or form.get("client_id") != known:
                return 400, {"error": "invalid_grant"}
            scope = self.refresh_scopes.get(form["refresh_token"])
            fresh = secrets.token_hex(12) if self.rotate_refresh else None
            if fresh:
                del self.refresh_tokens[form["refresh_token"]]
                self.grant_refresh(fresh, scope)
            return 200, self._issue(
                None, refresh=fresh, scope=scope, identity=self.refresh_id_token
            )
        original = self.codes.pop(form.get("code", ""), None)
        if original is None:
            return 400, {"error": "invalid_grant"}
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if challenge != original["code_challenge"] or original["code_challenge_method"] != "S256":
            return 400, {"error": "invalid_grant"}
        if form.get("redirect_uri") != original["redirect_uri"]:
            return 400, {"error": "unauthorized_client", "error_description": "invalid_redirect"}
        if form.get("client_id") != original["client_id"] or "client_secret" in form:
            return 400, {"error": "invalid_client"}
        refresh = secrets.token_hex(12)
        scope = original.get("scope")
        self.grant_refresh(refresh, scope)
        return 200, self._issue(
            self.nonce_override or original["nonce"], refresh=refresh, scope=scope
        )

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def end_headers(self) -> None:
                origin = self.headers.get("Origin")
                if origin is not None and origin in idp.allowed_origins:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                super().end_headers()

            def do_OPTIONS(self) -> None:
                self.send_response(204)
                self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "content-type")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                if parts.path == "/logout":
                    query = dict(parse_qsl(parts.query))
                    idp.logouts.append(query)
                    if query.get("client_id") != CLIENT_ID or "logout_uri" not in query:
                        self.send_error(400)
                        return
                    self.send_response(302)
                    self.send_header("Location", query["logout_uri"])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parts.path == "/pool/elsewhere":
                    idp.followed.append(parts.path)
                    self.send_error(404)
                    return
                if parts.path == "/pool/.well-known/jwks.json":
                    idp.jwks_requests += 1
                    if idp.redirect_jwks:
                        self.send_response(307)
                        self.send_header("Location", "/pool/elsewhere")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if idp.flood_jwks:
                        self._flood(idp.flood_jwks)
                        return
                    if idp.drip_jwks:
                        self._drip(idp.drip_jwks)
                        return
                    if idp.gzip_jwks:
                        packed = gzip.compress(b" " * 5_000_000 + b'{"keys": []}')
                        self.send_response(200)
                        self.send_header("Content-Encoding", "gzip")
                        self.send_header("Content-Length", str(len(packed)))
                        self.end_headers()
                        self.wfile.write(packed)
                        return
                    entries = jwks(idp.published_keys, idp.jwks_entry_overrides)
                    payload = idp.jwks_raw or json.dumps(entries).encode()
                    self.send_response(idp.jwks_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if parts.path != "/oauth2/authorize":
                    self.send_error(404)
                    return
                location = idp._authorize(dict(parse_qsl(parts.query)))
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                form = dict(parse_qsl(self.rfile.read(length).decode()))
                path = urlsplit(self.path).path
                body: dict[str, Any]
                if path == "/oauth2/elsewhere":
                    idp.followed.append(path)
                    status, body = 200, {}
                elif path == "/oauth2/token" and idp.flood_token:
                    self._flood(idp.flood_token)
                    return
                elif path == "/oauth2/token" and idp.redirect_token:
                    self.send_response(307)
                    self.send_header("Location", "/oauth2/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                elif path == "/oauth2/token":
                    status, body = idp._token(form)
                elif path == "/oauth2/revoke" and idp.revoke_raw is not None:
                    idp.revoke_requests.append(form)
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(idp.revoke_raw)))
                    self.end_headers()
                    self.wfile.write(idp.revoke_raw)
                    return
                elif path == "/oauth2/revoke":
                    idp.revoke_requests.append(form)
                    status, body = idp.revoke_status, {}
                else:
                    self.send_error(404)
                    return
                text = json.dumps(body)
                if idp.expires_in_raw is not None:
                    text = re.sub(
                        r'"expires_in": [^,}]+', f'"expires_in": {idp.expires_in_raw}', text
                    )
                payload = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _drip(self, pause: float) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for _ in range(100):
                        self.wfile.write(b" ")
                        self.wfile.flush()
                        time.sleep(pause)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True

            def _flood(self, total: int) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Connection", "close")
                self.end_headers()
                chunk = b" " * 1024
                try:
                    for _ in range(total // len(chunk)):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                        idp.flooded += len(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True

            def log_message(self, format: str, *args: object) -> None:
                pass

        return Handler
