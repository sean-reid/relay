"""An S3-compatible test server on this machine, named by RELAY_S3_ENDPOINT."""

import os
import socket
import time
from urllib.parse import urlparse
from uuid import uuid4

import boto3
from botocore.config import Config
from mypy_boto3_s3 import S3Client
from mypy_boto3_s3.type_defs import ObjectIdentifierTypeDef

ACCESS_KEY = "relay-test"
SECRET_KEY = "relay-test-secret"
REGION = "us-east-1"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
READY_SECONDS = 90
_ISOLATED = {
    "AWS_CONFIG_FILE": "/dev/null",
    "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_PROFILE": None,
    "AWS_DEFAULT_PROFILE": None,
}


def require_local(endpoint: str) -> str:
    host = urlparse(endpoint).hostname
    if host not in LOCAL_HOSTS:
        raise ValueError(f"{endpoint} is not a local endpoint; refusing to use it")
    return endpoint


def client_for(endpoint: str, secret_key: str = SECRET_KEY, read_timeout: float = 10) -> S3Client:
    return boto3.session.Session().client(
        "s3",
        endpoint_url=require_local(endpoint),
        region_name=REGION,
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=secret_key,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=2,
            read_timeout=read_timeout,
            retries={"max_attempts": 2, "mode": "standard"},
        ),
    )


def isolate_environment() -> dict[str, str | None]:
    """Cut the process off from any AWS configuration on the machine. Returns the old values."""
    before = {name: os.environ.get(name) for name in _ISOLATED}
    restore_environment(_ISOLATED)
    return before


def restore_environment(values: dict[str, str | None]) -> None:
    for name, value in values.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def wait_until_ready(endpoint: str) -> None:
    client = client_for(endpoint)
    deadline = time.monotonic() + READY_SECONDS
    while True:
        try:
            client.list_buckets()
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def make_bucket(client: S3Client) -> str:
    bucket = f"relay-{uuid4().hex[:24]}"
    client.create_bucket(Bucket=bucket)
    return bucket


def drop_bucket(client: S3Client, bucket: str) -> None:
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
        keys: list[ObjectIdentifierTypeDef] = [
            {"Key": item["Key"]} for item in page.get("Contents", [])
        ]
        if keys:
            client.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
    client.delete_bucket(Bucket=bucket)


def closed_endpoint() -> str:
    """A loopback URL nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"
