"""The boto3 clients the cloud stores use, with the short timeouts their classes ask for.

Region and credentials come from boto3's standard chain. An endpoint is only set to reach
DynamoDB Local or an S3-compatible server in tests.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config

from relay_store.calls import watch

if TYPE_CHECKING:
    from mypy_boto3_dynamodb import DynamoDBClient
    from mypy_boto3_s3 import S3Client

_DYNAMODB = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})
_S3 = Config(
    connect_timeout=2,
    read_timeout=10,
    retries={"max_attempts": 2, "mode": "standard"},
    signature_version="s3v4",
)
_LAMBDA = Config(connect_timeout=3, read_timeout=20, retries={"total_max_attempts": 1})
_SSM = Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2})
# 16 readers plus the 8 threads of an API fan-out that list a run's objects at the same time.
EVIDENCE_CONNECTIONS = 24
_EVIDENCE = Config(
    connect_timeout=2,
    read_timeout=3,
    retries={"total_max_attempts": 1},
    max_pool_connections=EVIDENCE_CONNECTIONS,
)


_SHARED: ContextVar[boto3.session.Session | None] = ContextVar("relay_store_session", default=None)


@contextmanager
def one_session() -> Iterator[None]:
    """Build every client made inside the block from one boto3 session, which loads each service's
    model once, not once per client. Only clients made inside the block share it."""
    token = _SHARED.set(boto3.session.Session())
    try:
        yield
    finally:
        _SHARED.reset(token)


def _session() -> boto3.session.Session:
    return _SHARED.get() or boto3.session.Session()


@dataclass(frozen=True)
class Limits:
    """Connect and read timeouts in seconds, and attempts per request, for a caller that needs
    one call to end within a known time: at worst attempts times (connect plus read)."""

    connect: float
    read: float
    attempts: int


def dynamodb_client(endpoint: str | None = None, limits: Limits | None = None) -> "DynamoDBClient":
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    config = _DYNAMODB
    if limits is not None:
        config = Config(
            connect_timeout=limits.connect,
            read_timeout=limits.read,
            retries={"total_max_attempts": limits.attempts},
        )
    return watch(_session().client("dynamodb", config=config, **options), "dynamodb")


def s3_client(endpoint: str | None = None, limits: Limits | None = None) -> "S3Client":
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    base = _S3
    if limits is not None:
        base = base.merge(
            Config(
                connect_timeout=limits.connect,
                read_timeout=limits.read,
                retries={"max_attempts": limits.attempts - 1, "mode": "standard"},
            )
        )
    # Virtual addressing makes a presigned URL name the region's host; the global host
    # answers 307 for a bucket outside us-east-1 and a presigned PUT cannot follow it.
    config = base.merge(Config(s3={"addressing_style": "path" if endpoint else "virtual"}))
    return watch(_session().client("s3", config=config, **options), "s3")


def s3_evidence_client(endpoint: str | None = None, limits: Limits | None = None) -> "S3Client":
    """A client that botocore never retries, so the evidence store's own deadline is the only
    retry budget. Timeouts are 2 s to connect and 3 s to read, or the limits given."""
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    base = _EVIDENCE
    if limits is not None:
        base = Config(
            connect_timeout=limits.connect,
            read_timeout=limits.read,
            retries={"total_max_attempts": 1},
            max_pool_connections=EVIDENCE_CONNECTIONS,
        )
    config = base.merge(Config(s3={"addressing_style": "path"})) if endpoint else base
    return watch(_session().client("s3", config=config, **options), "s3")


def lambda_client(endpoint: str | None = None) -> Any:
    """A Lambda client that never retries, for a caller that decides what a failure means."""
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    return _session().client("lambda", config=_LAMBDA, **options)


def ssm_client(endpoint: str | None = None) -> Any:
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    return _session().client("ssm", config=_SSM, **options)
