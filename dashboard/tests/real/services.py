"""DynamoDB Local and an S3-compatible server: the ones named by the environment, or new containers."""

import os
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

import boto3
from botocore.config import Config

DYNAMODB_IMAGE = "amazon/dynamodb-local:3.3.2"
S3_IMAGE = "rustfs/rustfs:1.0.6"
READY_SECONDS = 90
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}

# DynamoDB Local refuses an access key with a hyphen, and the API process has one key for both
# services, so the pair carries none.
ACCESS_KEY = "relaytest"
SECRET_KEY = "relaytestsecret"
REGION = "us-east-1"


@dataclass
class Services:
    dynamodb: str
    s3: str
    containers: list[str] = field(default_factory=list)

    def stop(self) -> None:
        for name in self.containers:
            subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)
        self.containers.clear()


AWS_NAMES = (
    "AWS_SESSION_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
)


def credentials() -> dict[str, str]:
    """The standard AWS variables set to the dummy pair, and nothing from this machine's AWS setup."""
    return {
        "AWS_ACCESS_KEY_ID": ACCESS_KEY,
        "AWS_SECRET_ACCESS_KEY": SECRET_KEY,
        "AWS_DEFAULT_REGION": REGION,
        "AWS_CONFIG_FILE": os.devnull,
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_EC2_METADATA_DISABLED": "true",
    }


def isolate_environment() -> None:
    """Make this process's own clients use the dummy pair and ignore any AWS setup around it."""
    for name in [*AWS_NAMES, *(n for n in os.environ if n.startswith("AWS_ENDPOINT_URL"))]:
        os.environ.pop(name, None)
    os.environ.update(credentials())


def require_dummy_pair() -> None:
    """Endpoints supplied from outside must accept the dummy pair; the environment must agree."""
    for name, expected in (
        ("AWS_ACCESS_KEY_ID", ACCESS_KEY),
        ("AWS_SECRET_ACCESS_KEY", SECRET_KEY),
    ):
        held = os.environ.get(name)
        if held is not None and held != expected:
            raise SystemExit(
                f"{name} is set to something else, but the endpoints in RELAY_DYNAMODB_ENDPOINT and "
                f"RELAY_S3_ENDPOINT must be run with the pair {ACCESS_KEY} / {SECRET_KEY} "
                "(DynamoDB Local refuses a key with a hyphen). Set the pair in the services and here."
            )


def _local(endpoint: str) -> str:
    if urlparse(endpoint).hostname not in LOCAL_HOSTS:
        raise SystemExit(f"{endpoint} is not a local endpoint; refusing to use it")
    return endpoint


def _published(name: str, port: int) -> str:
    done = subprocess.run(
        ["docker", "port", name, str(port)], capture_output=True, text=True, check=True
    )
    host_port = done.stdout.splitlines()[0].rsplit(":", 1)[1]
    return f"http://127.0.0.1:{host_port}"


def _run(name: str, image: str, port: int, env: dict[str, str]) -> str:
    flags = [item for key, value in env.items() for item in ("-e", f"{key}={value}")]
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1::{port}", *flags, image],
        capture_output=True,
        check=True,
    )
    return _published(name, port)


def _wait(probe: Callable[[], object]) -> None:
    deadline = time.monotonic() + READY_SECONDS
    while True:
        try:
            probe()
            return
        except Exception:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def dynamodb_client(endpoint: str) -> Any:
    return boto3.client(
        "dynamodb",
        endpoint_url=endpoint,
        config=Config(connect_timeout=2, read_timeout=5, retries={"total_max_attempts": 2}),
    )


def s3_client(endpoint: str) -> Any:
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )


def _remove_when_this_process_ends(names: list[str]) -> None:
    """Containers outlive a harness that is killed outright, so a detached watcher removes them."""
    script = (
        f"while kill -0 {os.getpid()} 2>/dev/null; do sleep 1; done; docker rm -f {' '.join(names)}"
    )
    subprocess.Popen(
        ["sh", "-c", script],
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def start() -> Services:
    """Use RELAY_DYNAMODB_ENDPOINT and RELAY_S3_ENDPOINT when set, else start containers.

    Containers started here use the dummy key pair. Endpoints supplied from outside must accept it,
    and a pair in the environment that differs from it stops the harness.
    """
    dynamodb = os.environ.get("RELAY_DYNAMODB_ENDPOINT")
    s3 = os.environ.get("RELAY_S3_ENDPOINT")
    if dynamodb or s3:
        require_dummy_pair()
    isolate_environment()
    services = Services(_local(dynamodb or ""), _local(s3 or "")) if dynamodb and s3 else None
    if services is None:
        suffix = uuid.uuid4().hex[:8]
        services = Services("", "")
        try:
            if dynamodb:
                services.dynamodb = _local(dynamodb)
            else:
                name = f"relay-dashboard-ddb-{suffix}"
                services.containers.append(name)
                services.dynamodb = _run(name, DYNAMODB_IMAGE, 8000, {})
            if s3:
                services.s3 = _local(s3)
            else:
                name = f"relay-dashboard-s3-{suffix}"
                services.containers.append(name)
                env = {"RUSTFS_ACCESS_KEY": ACCESS_KEY, "RUSTFS_SECRET_KEY": SECRET_KEY}
                services.s3 = _run(name, S3_IMAGE, 9000, env)
        except BaseException:
            services.stop()
            raise
    if services.containers:
        _remove_when_this_process_ends(services.containers)
    try:
        _wait(dynamodb_client(services.dynamodb).list_tables)
        _wait(s3_client(services.s3).list_buckets)
    except BaseException:
        services.stop()
        raise
    return services
