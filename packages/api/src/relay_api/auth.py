"""Who is calling. Behind API Gateway the authorizer already decided; the claims say who."""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import Request

from relay_api.errors import ApiError

READ = "runs:read"
WRITE = "runs:write"
LOG = logging.getLogger("relay_api")


@dataclass(frozen=True)
class Principal:
    subject: str


Authenticate = Callable[[Request, str], Principal]


def scope_for(method: str) -> str:
    """The scope a method needs, the way the gateway's routes assign them."""
    return READ if method in ("GET", "HEAD") else WRITE


def from_gateway(request: Request, scope: str) -> Principal:
    """Trust the claims the gateway's JWT authorizer put in the event.

    A request without them reached the function around the authorizer, which is refused.
    """
    event: Any = request.scope.get("aws.event")
    claims: Any = None
    if isinstance(event, dict):
        authorizer = event.get("requestContext", {}).get("authorizer", {})
        claims = authorizer.get("jwt", {}).get("claims") if isinstance(authorizer, dict) else None
    subject = claims.get("sub") if isinstance(claims, dict) else None
    if not isinstance(subject, str) or not subject:
        LOG.error("a request arrived without authorizer claims")
        raise ApiError(500, "internal_error", "The API is not configured to be reached this way.")
    return Principal(subject)
