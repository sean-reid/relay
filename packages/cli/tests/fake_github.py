"""A local HTTP server that speaks enough of the GitHub REST API to publish as an App."""

import base64
import hashlib
import json
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qs, urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

APP_ID = "123456"
INSTALLATION_ID = 77
TOKEN = "ghs_installation_token_for_tests"
MAX_BODY = 65_536
HEAD_SHA = "0123456789abcdef0123456789abcdef01234567"
TOKEN_LIFETIME = 3600


@dataclass
class Reply:
    """A scripted answer; status 0 drops the connection without one, 304 sends no body."""

    status: int
    message: str = "refused"
    headers: dict[str, str] = field(default_factory=dict)
    errors: list[dict[str, str]] = field(default_factory=list)


@dataclass
class Seen:
    method: str
    path: str
    authorization: str
    headers: dict[str, str]
    body: Any


def private_pem(key: rsa.RSAPrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def _decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


class ManualClock:
    """Wall and monotonic time that move only when a test sleeps or advances them.

    With `frozen=False` they follow the real clocks and a sleep or advance adds to them.
    """

    def __init__(self, frozen: bool = True) -> None:
        self._frozen = frozen
        self._start = time.time()
        self.elapsed = 0.0
        self.slept: list[float] = []

    def wall(self) -> float:
        return (self._start if self._frozen else time.time()) + self.elapsed

    def monotonic(self) -> float:
        return (1000.0 if self._frozen else time.monotonic()) + self.elapsed

    def advance(self, seconds: float) -> None:
        self.elapsed += seconds

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.elapsed += seconds


class _Server(ThreadingHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        return


class FakeGitHub:
    def __init__(
        self, key: rsa.RSAPrivateKey | None = None, clock: ManualClock | None = None
    ) -> None:
        self.key = key or rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.installed: set[str] = set()
        self.pulls: list[dict[str, Any]] = []
        self.repos: dict[str, Path] = {}
        self.comments: dict[tuple[str, int], list[str]] = {}
        self.page_size = 100
        self.endless = False
        self.refusals: dict[str, Reply] = {}
        self.requests: list[Seen] = []
        self.drop_after_create = 0
        self.etags = True
        self.full_reads = 0
        self.not_modified = 0
        self.delay = 0.0
        self.in_flight = 0
        self.most_in_flight = 0
        self.minted: list[Any] = []
        self.clock = clock or ManualClock(frozen=False)
        self.valid: set[str] = {TOKEN}
        self.expires: dict[str, float] = {}
        self._script: list[Reply] = []
        self._lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self) -> None:
                fake._handle(self, None)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                fake._handle(self, json.loads(self.rfile.read(length)) if length else None)

            def do_PATCH(self) -> None:
                self.do_POST()

            def do_PUT(self) -> None:
                self.do_POST()

            def do_DELETE(self) -> None:
                self.do_POST()

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = _Server(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    @property
    def authorizations(self) -> list[str]:
        return [seen.authorization.removeprefix("Bearer ") for seen in self.requests]

    def revoke(self, token: str) -> None:
        self.valid.discard(token)

    def script(self, *replies: Reply) -> None:
        """Answer the next requests with these refusals before answering normally."""
        self._script.extend(replies)

    def plant(
        self, repository: str, branch: str, base: str, state: str, sha: str, merged: bool = False
    ) -> str:
        number = len(self.pulls) + 1
        url = f"https://github.test/{repository}/pull/{number}"
        self.pulls.append(
            {
                "repository": repository,
                "branch": branch,
                "base": base,
                "html_url": url,
                "state": state,
                "merged_at": "2026-11-25T12:00:00Z" if merged else None,
                "merge_commit_sha": sha if merged else None,
                "head": {"sha": sha, "ref": branch},
                "number": number,
                "title": "",
                "body": None,
            }
        )
        return url

    def attach(self, repository: str, bare: Path) -> None:
        """Back `repository` with a bare git repository, as GitHub's own is.

        Pull requests of an attached repository follow its branches: a head is the branch's
        commit, a pull request is merged once a push to its base contains its head, and one
        whose head adds nothing to its base is refused with a 422. The repository refuses
        pushes that are not fast-forwards, as GitHub does for a protected branch.
        """
        self.repos[repository] = bare
        self._git(repository, "config", "receive.denyNonFastForwards", "true")

    def _git(self, repository: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.repos[repository]), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def _tip(self, repository: str, branch: str) -> str | None:
        done = self._git(repository, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        return done.stdout.strip() if done.returncode == 0 else None

    def _ahead(self, repository: str, head: str, base: str) -> int:
        done = self._git(repository, "rev-list", "--count", f"{base}..{head}")
        return int(done.stdout.strip() or 0)

    def _sync(self, pull: dict[str, Any]) -> None:
        """Bring an attached pull request up to what its repository holds now."""
        repository = pull["repository"]
        if repository not in self.repos or pull["merged_at"] or pull["state"] != "open":
            return
        tip = self._tip(repository, pull["branch"])
        base = self._tip(repository, pull["base"])
        if tip is None or base is None:
            return
        pull["head"]["sha"] = tip
        pull["merge_commit_sha"] = hashlib.sha1(f"test merge {tip} {base}".encode()).hexdigest()
        if self._git(repository, "merge-base", "--is-ancestor", tip, base).returncode != 0:
            return
        found = self._git(
            repository, "rev-list", "--first-parent", "--ancestry-path", f"{tip}..{base}"
        ).stdout.split()
        pull["merge_commit_sha"] = found[-1] if found else tip
        pull["merged_at"] = "2026-11-26T09:30:00Z"
        pull["state"] = "closed"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _handle(self, handler: BaseHTTPRequestHandler, body: Any) -> None:
        split = urlsplit(handler.path)
        seen = Seen(
            handler.command,
            handler.path,
            handler.headers.get("Authorization", ""),
            {name.lower(): value for name, value in handler.headers.items()},
            body,
        )
        with self._lock:
            self.requests.append(seen)
            scripted = self._script.pop(0) if self._script else None
            self.in_flight += 1
            self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            time.sleep(self.delay)
            self._answer(handler, seen, scripted, split, body)
        finally:
            with self._lock:
                self.in_flight -= 1

    def _answer(
        self,
        handler: BaseHTTPRequestHandler,
        seen: Seen,
        scripted: Reply | None,
        split: SplitResult,
        body: Any,
    ) -> None:
        if scripted is not None and scripted.status == 0:
            self._drop(handler)
            return
        if scripted is not None:
            message = f"{scripted.message} {seen.authorization}"
            payload: dict[str, Any] = {"message": message}
            if scripted.errors:
                payload["errors"] = [
                    entry | {"message": f"{entry.get('message', '')} {seen.authorization}"}
                    for entry in scripted.errors
                ]
            self._send(handler, scripted.status, payload, scripted.headers)
            return
        for suffix, refusal in self.refusals.items():
            if split.path.endswith(suffix):
                message = f"{refusal.message} {seen.authorization}"
                self._send(handler, refusal.status, {"message": message}, refusal.headers)
                return
        parts = split.path.strip("/").split("/")
        query = {name: values[0] for name, values in parse_qs(split.query).items()}
        if parts[0] == "app" or parts[-1] == "installation":
            problem = self.verify(seen.authorization)
            if problem:
                self._send(handler, 401, {"message": problem})
                return
            self._app_route(handler, parts, body)
            return
        token = seen.authorization.removeprefix("Bearer ")
        if token not in self.valid or self.clock.wall() >= self.expires.get(token, float("inf")):
            self._send(handler, 401, {"message": "Bad credentials"})
            return
        if handler.command in ("POST", "PATCH") and self._too_long(handler, parts, body):
            return
        if parts[0] == "repos" and parts[3] == "pulls" and len(parts) == 4:
            repository = "/".join(parts[1:3])
            if handler.command == "POST":
                self._create(handler, repository, body)
                return
            if handler.command == "GET":
                self._list(handler, repository, query)
                return
        if parts[0] == "repos" and parts[3] == "pulls" and len(parts) == 5:
            repository = "/".join(parts[1:3])
            number = int(parts[4])
            held = self.pulls[number - 1] if 0 < number <= len(self.pulls) else None
            if held is None or held["repository"] != repository:
                self._send(handler, 404, {"message": "Not Found"})
                return
            self._sync(held)
            if handler.command == "PATCH":
                for key in ("state", "title", "body"):
                    if key in body:
                        held[key] = body[key]
                if "base" in body:
                    held["base"] = body["base"]
            if handler.command in ("GET", "PATCH"):
                self._send(handler, 200, self._item(held))
                return
        if parts[0] == "repos" and len(parts) == 6 and parts[3] == "issues":
            self._comment(handler, "/".join(parts[1:3]), parts[4], parts[5], body)
            return
        self._send(handler, 404, {"message": "Not Found"})

    def _too_long(self, handler: BaseHTTPRequestHandler, parts: list[str], body: Any) -> bool:
        """Refuse a body past GitHub's limit of 65,536 characters with the 422 GitHub sends."""
        text = body.get("body") if isinstance(body, dict) else None
        if parts[0] != "repos" or not isinstance(text, str) or len(text) <= MAX_BODY:
            return False
        long = {
            "resource": "Issue",
            "code": "custom",
            "field": "body",
            "message": f"body is too long (maximum is {MAX_BODY} characters)",
        }
        self._send(handler, 422, {"message": "Validation Failed", "errors": [long]})
        return True

    def verify(self, authorization: str) -> str:
        token = authorization.removeprefix("Bearer ")
        try:
            header, claims, signature = token.split(".")
            self.key.public_key().verify(
                _decode(signature),
                f"{header}.{claims}".encode(),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            alg = json.loads(_decode(header))["alg"]
            data = json.loads(_decode(claims))
        except (ValueError, KeyError, InvalidSignature):
            return "A JSON web token could not be decoded"
        now = self.clock.wall()
        if alg != "RS256" or data["iss"] != APP_ID:
            return "Issuer or algorithm is wrong"
        if not data["iat"] <= now - 30 or not now < data["exp"] <= now + 540 + 5:
            return "Expiration time or issued at is wrong"
        if data["exp"] - data["iat"] > 600:
            return "Expiration time is too far ahead"
        return ""

    def _app_route(self, handler: BaseHTTPRequestHandler, parts: list[str], body: Any) -> None:
        if parts[-1] == "installation":
            repository = "/".join(parts[1:3])
            if repository not in self.installed:
                self._send(handler, 404, {"message": "Not Found"})
                return
            self._send(handler, 200, {"id": INSTALLATION_ID})
            return
        if parts[1:] == ["installations", str(INSTALLATION_ID), "access_tokens"]:
            self.minted.append(body)
            token = TOKEN if len(self.minted) == 1 else f"{TOKEN}_{len(self.minted)}"
            expires = self.clock.wall() + TOKEN_LIFETIME
            self.valid.add(token)
            self.expires[token] = expires
            stamp = datetime.fromtimestamp(expires, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
            self._send(handler, 201, {"token": token, "expires_at": stamp})
            return
        self._send(handler, 404, {"message": "Not Found"})

    def _comment(
        self, handler: BaseHTTPRequestHandler, repository: str, number: str, tail: str, body: Any
    ) -> None:
        index = int(number)
        held = self.pulls[index - 1] if 0 < index <= len(self.pulls) else None
        if tail != "comments" or handler.command != "POST" or held is None:
            self._send(handler, 404, {"message": "Not Found"})
            return
        if held["repository"] != repository:
            self._send(handler, 404, {"message": "Not Found"})
            return
        said = self.comments.setdefault((repository, index), [])
        said.append(body["body"])
        url = f"https://github.test/{repository}/pull/{index}#issuecomment-{len(said)}"
        self._send(handler, 201, {"id": len(said), "body": body["body"], "html_url": url})

    def _create(self, handler: BaseHTTPRequestHandler, repository: str, body: Any) -> None:
        number = len(self.pulls) + 1
        sha = HEAD_SHA
        if repository in self.repos:
            tip = self._tip(repository, body["head"])
            if tip is None or self._tip(repository, body["base"]) is None:
                invalid = {"resource": "PullRequest", "code": "invalid", "field": "head"}
                self._send(handler, 422, {"message": "Validation Failed", "errors": [invalid]})
                return
            if self._ahead(repository, body["head"], body["base"]) == 0:
                text = f"No commits between {body['base']} and {body['head']}"
                none = {"resource": "PullRequest", "code": "custom", "message": text}
                self._send(handler, 422, {"message": "Validation Failed", "errors": [none]})
                return
            sha = tip
        self.plant(repository, body["head"], body["base"], "open", sha)
        self.pulls[-1]["title"] = body.get("title", "")
        self.pulls[-1]["body"] = body.get("body")
        self.pulls[-1]["html_url"] = f"https://github.test/{repository}/pull/{number}"
        if self.drop_after_create:
            self.drop_after_create -= 1
            self._drop(handler)
            return
        self._send(handler, 201, self._item(self.pulls[-1]))

    @staticmethod
    def _drop(handler: BaseHTTPRequestHandler) -> None:
        handler.close_connection = True
        handler.connection.shutdown(socket.SHUT_RDWR)

    def _item(self, pull: dict[str, Any]) -> dict[str, Any]:
        self._sync(pull)
        keys = (
            "html_url",
            "state",
            "merged_at",
            "merge_commit_sha",
            "head",
            "number",
            "title",
            "body",
        )
        return (
            {key: pull[key] for key in keys}
            | {"base": {"ref": pull["base"]}, "merged": bool(pull["merged_at"])}
            | {"url": "https://api.invalid/never-used"}
        )

    def _list(
        self, handler: BaseHTTPRequestHandler, repository: str, query: dict[str, str]
    ) -> None:
        owner = repository.partition("/")[0]
        branch = query["head"].removeprefix(f"{owner}:")
        assert query["head"] == f"{owner}:{branch}"
        assert query["state"] == "all"
        matching = [
            self._item(pull)
            for pull in self.pulls
            if (pull["repository"], pull["branch"], pull["base"])
            == (repository, branch, query["base"])
        ]
        page = int(query.get("page", "1"))
        size = min(self.page_size, int(query.get("per_page", "30")))
        chunk = matching[(page - 1) * size : page * size]
        headers = {}
        if page * size < len(matching) or self.endless:
            following = f"{self.url}/repos/{repository}/pulls?" + "&".join(
                f"{name}={value}" for name, value in query.items() if name != "page"
            )
            headers["Link"] = f'<{following}&page={page + 1}>; rel="next"'
        self._send(handler, 200, chunk, headers)

    def _send(
        self,
        handler: BaseHTTPRequestHandler,
        status: int,
        payload: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = b"" if status == 304 else json.dumps(payload).encode()
        headers = dict(headers or {})
        if self.etags and status == 200 and handler.command == "GET":
            etag = '"' + hashlib.sha1(raw).hexdigest() + '"'
            headers["ETag"] = etag
            with self._lock:
                fresh = handler.headers.get("If-None-Match") == etag
                self.not_modified += fresh
                self.full_reads += not fresh
            if fresh:
                status, raw = 304, b""
        handler.send_response(status)
        if raw:
            handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            handler.send_header(name, value)
        handler.end_headers()
        handler.wfile.write(raw)
