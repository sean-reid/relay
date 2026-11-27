"""The boto3 clients the cloud stores use, with the short timeouts their classes ask for.

Region and credentials come from boto3's standard chain. An endpoint is only set to reach
DynamoDB Local or an S3-compatible server in tests.
"""

from typing import TYPE_CHECKING, Any

import boto3
from botocore.config import Config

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
_S3_AT_ENDPOINT = _S3.merge(Config(s3={"addressing_style": "path"}))
_EVIDENCE = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})
_EVIDENCE_AT_ENDPOINT = _EVIDENCE.merge(Config(s3={"addressing_style": "path"}))


def dynamodb_client(endpoint: str | None = None) -> "DynamoDBClient":
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    return boto3.session.Session().client("dynamodb", config=_DYNAMODB, **options)


def s3_client(endpoint: str | None = None) -> "S3Client":
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    config = _S3_AT_ENDPOINT if endpoint else _S3
    return boto3.session.Session().client("s3", config=config, **options)


def s3_evidence_client(endpoint: str | None = None) -> "S3Client":
    """A client with 2 second connect and 3 second read timeouts that botocore never retries, so
    the evidence store's own deadline is the only retry budget."""
    options: dict[str, Any] = {"endpoint_url": endpoint} if endpoint else {}
    config = _EVIDENCE_AT_ENDPOINT if endpoint else _EVIDENCE
    return boto3.session.Session().client("s3", config=config, **options)
