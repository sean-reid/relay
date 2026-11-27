"""What every route is handed: the stores, and the caller."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request

from relay_api.auth import Authenticate, Principal
from relay_api.guard import PRINCIPAL
from relay_store.records import Records
from relay_store.s3 import S3Inputs
from relay_store.scratch import Scratch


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
    """The caller the guard authenticated before routing."""
    principal: Principal = request.scope[PRINCIPAL]
    return principal


Owner = Annotated[Principal, Depends(caller)]
Stores = Annotated[Services, Depends(services)]
