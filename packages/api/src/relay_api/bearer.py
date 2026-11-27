"""Verify the bearer access token in the process, for `relay-api serve`."""

import time
from collections.abc import Callable, Collection

from fastapi import Request

from relay_api.auth import Principal
from relay_api.errors import ApiError
from relay_auth.verify import TokenError, Verifier

_CHALLENGE = {"WWW-Authenticate": "Bearer"}


class BearerAuth:
    """Checks signature, issuer, expiry, token use, and client against the issuer's keys.

    The route's scope must be among the token's scopes under `resource`, as the gateway's
    route scopes are.
    """

    def __init__(
        self,
        issuer: str,
        client_ids: Collection[str],
        resource: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._verifier = Verifier(issuer, client_ids)
        self._resource = resource
        self._clock = clock

    def __call__(self, request: Request, scope: str) -> Principal:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise ApiError(
                401, "unauthorized", "Send an access token as a bearer token.", None, _CHALLENGE
            )
        try:
            claims = self._verifier.access(token.strip(), self._clock())
        except TokenError:
            raise ApiError(
                401, "unauthorized", "The access token is not valid.", None, _CHALLENGE
            ) from None
        granted = claims.get("scope")
        scopes = granted.split() if isinstance(granted, str) else []
        if f"{self._resource}/{scope}" not in scopes:
            raise ApiError(
                403, "forbidden", "The access token does not carry the scope this route needs."
            )
        return Principal(claims["sub"])
