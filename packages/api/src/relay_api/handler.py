"""The Lambda entry point: API Gateway HTTP API events into the app."""

from typing import Any

from mangum import Mangum

from relay_api.auth import from_gateway
from relay_api.config import build_app

_adapter: Mangum | None = None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Build the app on the first invocation, so importing this module needs no environment."""
    global _adapter
    if _adapter is None:
        _adapter = Mangum(build_app(from_gateway), lifespan="off")
    response: dict[str, Any] = _adapter(event, context)
    return response
