"""CORS for a browser on another origin, for the local server. API Gateway answers it in a deployment.

Nothing is allowed unless an origin is listed, origins match exactly, and a preflight is answered
without a token. Every other request meets the guard first, and its answer, an error included,
carries the headers a browser needs to read it.
"""

import ipaddress
from collections.abc import Iterable
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
HEADERS = ("authorization", "content-type")
EXPOSED = ("retry-after",)
MAX_AGE = 3600


class OriginError(ValueError):
    pass


def loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_origin(value: str) -> str:
    """The origin `value` names, or OriginError for a wildcard, a path, or anything not exact."""
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError as error:
        raise OriginError(f"{value!r} has a bad port") from error
    if parts.scheme not in ("http", "https") or not parts.hostname or "*" in value:
        raise OriginError(f"{value!r} is not an exact http or https origin")
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        raise OriginError(f"{value!r} is not an origin: it has more than a scheme, host, and port")
    if parts.scheme == "http" and not loopback(parts.hostname):
        raise OriginError(f"{value!r} is http; only https or a loopback host is allowed")
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    default = {"http": 80, "https": 443}[parts.scheme]
    return f"{parts.scheme}://{host}" + (f":{port}" if port not in (None, default) else "")


class Cors:
    def __init__(self, app: ASGIApp, origins: Iterable[str]) -> None:
        self._app = app
        self._origins = frozenset(origins)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        listed = origin is not None and origin in self._origins
        if listed and scope["method"] == "OPTIONS" and "access-control-request-method" in headers:
            await self._preflight(headers, str(origin), send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                out = MutableHeaders(scope=message)
                if listed:
                    out["Access-Control-Allow-Origin"] = str(origin)
                    out["Access-Control-Expose-Headers"] = ", ".join(EXPOSED)
                out.append("Vary", "Origin")
            await send(message)

        await self._app(scope, receive, with_headers)

    async def _preflight(self, headers: Headers, origin: str, send: Send) -> None:
        method = headers.get("access-control-request-method", "").upper()
        asked = [
            name.strip().lower()
            for name in headers.get("access-control-request-headers", "").split(",")
            if name.strip()
        ]
        answer: list[tuple[bytes, bytes]] = [(b"vary", b"Origin"), (b"content-length", b"0")]
        if method in METHODS and all(name in HEADERS for name in asked):
            answer += [
                (b"access-control-allow-origin", origin.encode()),
                (b"access-control-allow-methods", ", ".join(METHODS).encode()),
                (b"access-control-allow-headers", ", ".join(HEADERS).encode()),
                (b"access-control-max-age", str(MAX_AGE).encode()),
            ]
        await send({"type": "http.response.start", "status": 204, "headers": answer})
        await send({"type": "http.response.body", "body": b""})


def allow_origins(app: FastAPI, origins: Iterable[str]) -> None:
    """Answer CORS for these origins, outside the guard so a preflight needs no token."""
    listed = tuple(origins)
    if listed:
        app.add_middleware(Cors, origins=listed)
