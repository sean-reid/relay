"""A local stand-in for a hosted UI's OAuth endpoints."""

import base64
import hashlib
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import TracebackType
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

CLIENT_ID = "cli-client-123"
EMAIL = "owner@example.com"
SUB = "11111111-2222-3333-4444-555555555555"


def jwt(claims: dict[str, Any]) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part(claims)}.{secrets.token_urlsafe(16)}"


class FakeIdp:
    """Serves /oauth2/authorize, /oauth2/token, and /oauth2/revoke on a free loopback port."""

    def __init__(self) -> None:
        self.authorize_mode = "ok"
        self.refuse_token = False
        self.omit_access_token = False
        self.nonce_override: str | None = None
        self.rotate_refresh = False
        self.expires_in = 3600
        self.fail_status: int | None = None
        self.revoke_status = 200
        self.redirect_token = False
        self.followed: list[str] = []
        self.authorize_queries: list[dict[str, str]] = []
        self.token_requests: list[dict[str, str]] = []
        self.revoke_requests: list[dict[str, str]] = []
        self.issued: list[str] = []
        self.codes: dict[str, dict[str, str]] = {}
        self.refresh_tokens: dict[str, str] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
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

    def grant_refresh(self, refresh_token: str) -> None:
        self.refresh_tokens[refresh_token] = CLIENT_ID

    def _issue(self, nonce: str | None, *, refresh: str | None) -> dict[str, Any]:
        access = jwt({"token_use": "access", "sub": SUB, "jti": secrets.token_hex(8)})
        body: dict[str, Any] = {"access_token": access, "token_type": "Bearer"}
        body["expires_in"] = self.expires_in
        self.issued.append(access)
        if nonce is not None:
            claims = {"token_use": "id", "sub": SUB, "email": EMAIL, "nonce": nonce}
            body["id_token"] = jwt(claims)
            self.issued.append(body["id_token"])
        if refresh is not None:
            body["refresh_token"] = refresh
            self.issued.append(refresh)
        if self.omit_access_token:
            del body["access_token"]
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
            return self.fail_status, {"error": "server_error"}
        if self.refuse_token:
            return 400, {"error": "invalid_grant"}
        if form.get("grant_type") == "refresh_token":
            known = self.refresh_tokens.get(form.get("refresh_token", ""))
            if known is None or form.get("client_id") != known:
                return 400, {"error": "invalid_grant"}
            fresh = secrets.token_hex(12) if self.rotate_refresh else None
            if fresh:
                del self.refresh_tokens[form["refresh_token"]]
                self.grant_refresh(fresh)
            return 200, self._issue(None, refresh=fresh)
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
        self.grant_refresh(refresh)
        return 200, self._issue(self.nonce_override or original["nonce"], refresh=refresh)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        idp = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                parts = urlsplit(self.path)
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
                if path == "/oauth2/elsewhere":
                    idp.followed.append(path)
                    status, body = 200, {}
                elif path == "/oauth2/token" and idp.redirect_token:
                    self.send_response(307)
                    self.send_header("Location", "/oauth2/elsewhere")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                elif path == "/oauth2/token":
                    status, body = idp._token(form)
                elif path == "/oauth2/revoke":
                    idp.revoke_requests.append(form)
                    status, body = idp.revoke_status, {}
                else:
                    self.send_error(404)
                    return
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                pass

        return Handler
