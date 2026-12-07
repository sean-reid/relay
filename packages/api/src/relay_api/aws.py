"""The AWS clients the API builds outside the stores, one session and one client per service."""

import threading
from typing import Any, Literal

import boto3
from botocore.config import Config

_LOCK = threading.Lock()
_CLIENTS: dict[str, Any] = {}
_SESSION: list[boto3.session.Session] = []


def client(service: Literal["ssm", "lambda"], config: Config) -> Any:
    """The process's client for `service`, built on first use. Building makes no request, and a
    failure to build is raised and retried by the next call."""
    with _LOCK:
        if service not in _CLIENTS:
            if not _SESSION:
                _SESSION.append(boto3.session.Session())
            _CLIENTS[service] = _SESSION[0].client(service, config=config)
        return _CLIENTS[service]
