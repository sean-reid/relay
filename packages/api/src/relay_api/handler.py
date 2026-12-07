"""The Lambda entry point: API Gateway HTTP API events into the app."""

import os
from typing import Any

from mangum import Mangum

from relay_api import advice, nudge
from relay_api.auth import from_gateway
from relay_api.config import build_app

_adapter: Mangum | None = None

advice.warm(os.environ)
nudge.warm(os.environ)


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Build the app on the first invocation. Importing this module reads the environment only to
    warm the advice and starter clients, and a failure there is logged and left for the first use."""
    global _adapter
    if _adapter is None:
        _adapter = Mangum(build_app(from_gateway), lifespan="off")
    response: dict[str, Any] = _adapter(event, context)
    return response
