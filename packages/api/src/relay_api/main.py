"""relay-api: serve the control API locally, verifying bearer tokens itself."""

import argparse
import ipaddress
import os
import sys
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

from fastapi import FastAPI

from relay_api.bearer import BearerAuth
from relay_api.config import build_app
from relay_api.cors import OriginError, allow_origins, parse_origin
from relay_store.errors import StoreError

ISSUER = "RELAY_AUTH_ISSUER"
CLIENTS = "RELAY_API_CLIENT_IDS"
RESOURCE = "RELAY_API_RESOURCE"
ORIGINS = "RELAY_API_ALLOW_ORIGINS"
DEFAULT_RESOURCE = "relay-api"


class ServeError(Exception):
    pass


def _loopback(host: str | None) -> bool:
    if host == "localhost":
        return True
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def serving_app(
    environ: Mapping[str, str] = os.environ, allowed_origins: Sequence[str] = ()
) -> FastAPI:
    """The app with in-process token verification, configured from the environment.

    RELAY_AUTH_ISSUER names the issuer, RELAY_API_CLIENT_IDS the comma separated app client
    ids allowed in, and RELAY_API_RESOURCE (default relay-api) the prefix of the route scopes.
    A browser on another origin gets CORS only for the origins in RELAY_API_ALLOW_ORIGINS (comma
    separated) and `allowed_origins`.
    """
    issuer = environ.get(ISSUER, "").rstrip("/")
    clients = [item.strip() for item in environ.get(CLIENTS, "").split(",") if item.strip()]
    if not issuer or not clients:
        raise ServeError(f"{ISSUER} and {CLIENTS} must be set")
    parts = urlsplit(issuer)
    if parts.scheme != "https" and not (parts.scheme == "http" and _loopback(parts.hostname)):
        raise ServeError(f"{ISSUER} must be an https URL, or http on a loopback host")
    listed = [item.strip() for item in environ.get(ORIGINS, "").split(",") if item.strip()]
    try:
        origins = dict.fromkeys(parse_origin(item) for item in [*listed, *allowed_origins])
    except OriginError as error:
        raise ServeError(str(error)) from error
    auth = BearerAuth(issuer, clients, environ.get(RESOURCE) or DEFAULT_RESOURCE)
    app = build_app(auth, environ)
    allow_origins(app, origins)
    return app


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="relay-api", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Run the API with uvicorn.")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help=f"Answer CORS for this exact origin; repeatable, also read from {ORIGINS}.",
    )
    args = parser.parse_args(argv)
    try:
        app = serving_app(allowed_origins=args.allow_origin)
    except (ServeError, StoreError, TypeError) as error:
        print(f"relay-api: {error}", file=sys.stderr)
        return 2
    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, access_log=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
