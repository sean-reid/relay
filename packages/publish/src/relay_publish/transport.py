"""One REST client for the GitHub API: a timeout on each call and one retry after a short rate limit."""

import math
import re
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol

import httpx2

from relay_publish.conditional import ConditionalCache
from relay_publish.pacing import Pacer
from relay_publish.publish import PublishError

CONNECT_TIMEOUT_SECONDS = 5.0
TIMEOUT_SECONDS = 20.0
TRANSPORT_RETRIES = 2
TRANSPORT_BACKOFF_SECONDS = 0.5
MAX_RETRY_AFTER_SECONDS = 60.0
MIN_RETRY_WAIT_SECONDS = 1.0
OUTSIDE_API = "GitHub pointed at an address outside its API; nothing was sent"
_DEFAULT_PORTS = {"http": 80, "https": 443}
_UNSAFE = re.compile(r"\\|%(?:25)*(?:2e|2f|5c)", re.IGNORECASE)
_PATH = re.compile(r"^(?:[a-z][a-z0-9+.-]*://[^/?#]*)?(?P<path>[^?#]*)", re.IGNORECASE)
_NOTHING_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout)
_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "relay",
}


class ApiError(PublishError):
    """GitHub refused a request, or could not be reached (`unreachable`, with status 0).

    `retry_after` is the wait in seconds a rate limit asked for. `errors` are the entries of
    the response's own `errors` list, each as resource, code and message, credentials removed.
    """

    def __init__(
        self,
        message: str,
        status: int,
        rate_limited: bool = False,
        retry_after: float | None = None,
        unreachable: bool = False,
        errors: tuple[tuple[str, str, str], ...] = (),
    ) -> None:
        super().__init__(message)
        self.errors = errors
        self.status = status
        self.rate_limited = rate_limited
        self.retry_after = retry_after
        self.unreachable = unreachable


def _unreachable(error: Exception) -> ApiError:
    text = f"GitHub could not be reached ({type(error).__name__})"
    return ApiError(text, 0, unreachable=True)


class TokenSource(Protocol):
    def current(self) -> str:
        """The token to send now."""
        ...

    def reject(self, token: str) -> bool:
        """Forget `token` after a 401; True if `current` will now answer with a fresh one."""
        ...


class StaticToken:
    def __init__(self, token: str) -> None:
        self._token = token

    def current(self) -> str:
        return self._token

    def reject(self, token: str) -> bool:
        return False

    def __repr__(self) -> str:
        return "StaticToken()"


def _message(response: httpx2.Response) -> str:
    try:
        payload = response.json()
        return str(payload["message"]) if isinstance(payload, dict) else ""
    except (ValueError, KeyError):
        return ""


def _errors(response: httpx2.Response, secrets: set[str]) -> tuple[tuple[str, str, str], ...]:
    try:
        payload = response.json()
        entries = payload["errors"] if isinstance(payload, dict) else []
        return tuple(
            (
                _redacted(str(e.get("resource", "")), secrets),
                _redacted(str(e.get("code", "")), secrets),
                _redacted(str(e.get("message", "")), secrets),
            )
            for e in entries
            if isinstance(e, dict)
        )
    except (ValueError, KeyError, TypeError):
        return ()


def _rate_limited(response: httpx2.Response) -> bool:
    if response.status_code == 429:
        return True
    if response.status_code != 403:
        return False
    return (
        "Retry-After" in response.headers
        or response.headers.get("X-RateLimit-Remaining") == "0"
        or "rate limit" in _message(response).lower()
    )


def _redacted(text: str, secrets: set[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text


def _normal(url: str) -> str:
    try:
        return str(httpx2.URL(url))
    except httpx2.InvalidURL:
        return url


def _port(url: httpx2.URL) -> int | None:
    return url.port or _DEFAULT_PORTS.get(url.scheme)


def _within(url: httpx2.URL, base: httpx2.URL) -> bool:
    """Same scheme, host and port as `base`, no userinfo, and a path under the base's path."""
    prefix = base.raw_path.split(b"?")[0].decode().rstrip("/")
    path = url.raw_path.split(b"?")[0].decode()
    return (
        (url.scheme, url.host, _port(url)) == (base.scheme, base.host, _port(base))
        and not url.userinfo
        and path.startswith(f"{prefix}/")
    )


def _seconds(raw: str) -> int | None:
    """A header value of ASCII digits, at most ten of them; anything else is no hint."""
    raw = raw.strip()
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 10 else None


class Api:
    """The REST calls relay makes, with the token taken from a source on each request."""

    def __init__(
        self,
        base: str,
        token: str | TokenSource,
        sleep: Callable[[float], None] = time.sleep,
        *,
        wall: Callable[[], float] = time.time,
        pacer: Pacer | None = None,
        cache: ConditionalCache | None = None,
    ) -> None:
        self._base = _normal(base.rstrip("/")).rstrip("/")
        self._source = StaticToken(token) if isinstance(token, str) else token
        self._sleep = sleep
        self._wall = wall
        self._pacer = pacer or Pacer(sleep)
        self._cache = ConditionalCache() if cache is None else cache
        self._used: set[str] = set()
        self._client = httpx2.Client(
            timeout=httpx2.Timeout(
                TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS, pool=CONNECT_TIMEOUT_SECONDS
            ),
            headers=_HEADERS,
        )

    def __repr__(self) -> str:
        return f"Api({self._base!r})"

    def send(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, str] | None = None,
    ) -> httpx2.Response:
        url = self._target(path)
        with self._pacer.lock:
            response = self._authorized(method, url, body, params)
            wait = self._hint(response)
            if wait is not None and wait <= MAX_RETRY_AFTER_SECONDS:
                self._sleep(max(wait, MIN_RETRY_WAIT_SECONDS))
                response = self._authorized(method, url, body, params)
                wait = self._hint(response)
        if response.status_code >= 300:
            raise self._refusal(method, url, response, wait)
        return response

    def _target(self, path: str) -> str:
        """The one URL to send for `path`, refused unless it stays inside the base's API."""
        raw = path if path.lower().startswith(("http://", "https://")) else f"{self._base}{path}"
        match = _PATH.match(raw)
        route = match["path"] if match else ""
        if _UNSAFE.search(route) or {".", ".."} & set(route.split("/")):
            raise PublishError(OUTSIDE_API)
        try:
            base = httpx2.URL(self._base)
        except httpx2.InvalidURL:
            return raw
        try:
            url = httpx2.URL(raw)
        except httpx2.InvalidURL:
            raise PublishError(OUTSIDE_API) from None
        if not _within(url, base):
            raise PublishError(OUTSIDE_API)
        return str(url)

    def _hint(self, response: httpx2.Response) -> float | None:
        """The wait a rate-limited response asks for, or None when it gave no usable hint."""
        if not _rate_limited(response):
            return None
        headers = response.headers
        wait = _seconds(headers.get("Retry-After", ""))
        if wait is None:
            reset = _seconds(headers.get("X-RateLimit-Reset", ""))
            if reset is None:
                return None
            wait = max(math.ceil(reset - self._wall()), 0)
        return float(wait)

    def _authorized(
        self,
        method: str,
        url: str,
        body: Mapping[str, Any] | None,
        params: Mapping[str, str] | None,
    ) -> httpx2.Response:
        token = self._source.current()
        self._used.add(token)
        response = self._request(method, url, body, params, token)
        if response.status_code == 401 and self._source.reject(token):
            token = self._source.current()
            self._used.add(token)
            response = self._request(method, url, body, params, token)
        return response

    def _request(
        self,
        method: str,
        url: str,
        body: Mapping[str, Any] | None,
        params: Mapping[str, str] | None,
        token: str,
    ) -> httpx2.Response:
        if method != "GET" and (scope := self._repository_pulls(url)):
            self._cache.forget(scope)
        for attempt in range(TRANSPORT_RETRIES + 1):
            try:
                return self._attempt(method, url, body, params, token)
            except httpx2.TransportError as error:
                unsent = method == "GET" or isinstance(error, _NOTHING_SENT)
                if not unsent or attempt == TRANSPORT_RETRIES:
                    raise _unreachable(error) from None
                self._sleep(TRANSPORT_BACKOFF_SECONDS * 2**attempt)
            except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as error:
                raise _unreachable(error) from None
        raise AssertionError("unreachable")

    def _attempt(
        self,
        method: str,
        url: str,
        body: Mapping[str, Any] | None,
        params: Mapping[str, str] | None,
        token: str,
    ) -> httpx2.Response:
        self._pacer.before(method)
        try:
            request = self._client.build_request(
                method,
                url,
                json=body,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            )
            key = str(request.url)
            if method == "GET" and (etag := self._cache.etag(key)):
                request.headers["If-None-Match"] = etag
            response = self._client.send(request)
        finally:
            self._pacer.after(method)
        if method != "GET":
            return response
        if response.status_code == 304:
            if (held := self._cache.replay(key, request)) is not None:
                return held
            request.headers.pop("If-None-Match", None)
            self._pacer.before(method)
            try:
                response = self._client.send(request)
            finally:
                self._pacer.after(method)
        self._cache.remember(key, response)
        return response

    def _repository_pulls(self, url: str) -> str | None:
        """The URL prefix of every pull request read for the repository `url` belongs to."""
        parts = url.removeprefix(self._base).partition("?")[0].split("/")
        if len(parts) < 4 or parts[1] != "repos":
            return None
        return f"{self._base}/repos/{parts[2]}/{parts[3]}/pulls"

    def _refusal(
        self, method: str, url: str, response: httpx2.Response, wait: float | None
    ) -> ApiError:
        message = _message(response)
        for token in self._used:
            message = message.replace(token, "[redacted]")
        route = url.removeprefix(self._base).partition("?")[0]
        text = f"GitHub refused {method} {route} with {response.status_code}: {message}"
        return ApiError(
            text.rstrip(": "),
            response.status_code,
            _rate_limited(response),
            wait,
            errors=_errors(response, self._used),
        )

    def close(self) -> None:
        self._client.close()
