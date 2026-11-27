"""What every route is handed: the stores, and the caller."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from relay_api.auth import Authenticate, Principal, scope_for
from relay_api.errors import ApiError
from relay_store.records import Records
from relay_store.s3 import S3Inputs
from relay_store.scratch import Scratch

MAX_BODY_BYTES = 5 << 20


@dataclass(frozen=True)
class Services:
    records: Records
    inputs: S3Inputs
    scratch: Scratch
    authenticate: Authenticate
    version: str


def services(request: Request) -> Services:
    found: Services = request.app.state.services
    return found


def caller(request: Request) -> Principal:
    """Refuse an oversized body, then authenticate. Every route depends on it."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "too_large", "The request body is too large.")
    return services(request).authenticate(request, scope_for(request.method))


Owner = Annotated[Principal, Depends(caller)]
Stores = Annotated[Services, Depends(services)]
