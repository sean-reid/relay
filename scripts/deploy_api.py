"""Publish the API to its Lambda function and move the live alias to it.

    uv run python scripts/deploy_api.py --zip dist/relay-api.zip --function NAME
        [--alias live] [--check-url URL] [--dry-run]
    uv run python scripts/deploy_api.py --republish --function NAME [--check-url URL]

--zip uploads the package, waits for the update, publishes a version, and moves the alias to it.
--republish uploads nothing: it publishes the function's current code and configuration and
moves the alias to that, which is how a tofu change to memory, timeout, or environment goes live.

--check-url is the API's unauthenticated /health, requested after the move with no token. It
must answer 200 with JSON holding a non-empty `version`, which only the function can produce.
Any other result on every one of 5 tries, 3 s apart (a 5xx, a 401 or 403, other content, a
timeout, a refused connection) moves the alias back to the version it had and exits 1.

Credentials and region come from the standard AWS chain. Exit 2 is bad input, 1 is a failed
deploy or check. The wait for the code update gives up after 120 s plus the call in flight, and a
call can take 3 tries of up to 60 s each.
"""

import argparse
import base64
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import boto3
from botocore.config import Config
from botocore.exceptions import ParamValidationError

from deploy_dashboard import InputError, failure, refuse_ambient_endpoints

SIZE_LIMIT = 45 * 1024 * 1024
POLL_SECONDS = 2.0
BROKER_MODULE = "relay_broker/handler.py"
API_MODULE = "relay_api/handler.py"
WAIT_SECONDS = 120.0
CHECK_TRIES = 5
CHECK_PAUSE = 3.0
CHECK_TIMEOUT = 10.0


class DeployError(Exception):
    pass


class HashMismatchError(DeployError):
    """The code Lambda took from S3 is not the package's."""


@dataclass(frozen=True)
class Location:
    """A package that is already in S3, with what the local copy says about it: the file names it
    holds and its CodeSha256, which Lambda must report for the code it takes from there."""

    bucket: str
    key: str
    version: str
    names: frozenset[str]
    sha: str
    size: int


@dataclass(frozen=True)
class Verdict:
    ok: bool
    detail: str


def check_zip(path: Path) -> bytes:
    if not path.is_file():
        raise InputError(f"{path} is not a file; run scripts/package-api.sh")
    size = path.stat().st_size
    if size > SIZE_LIMIT:
        raise InputError(f"{path} is {size} bytes, over the {SIZE_LIMIT} byte limit")
    if not zipfile.is_zipfile(path):
        raise InputError(f"{path} is not a zip")
    return path.read_bytes()


def check_package(path: Path, bucket: str, key: str, version: str) -> Location:
    """The checks of check_zip on the local copy of a package that was uploaded to S3."""
    check_zip(path)
    with zipfile.ZipFile(path) as archive:
        names = frozenset(archive.namelist())
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    return Location(
        bucket, key, version, names, base64.b64encode(sha.digest()).decode(), path.stat().st_size
    )


def require_handler(client: Any, function: str, source: bytes | Location) -> None:
    """Refuse a zip that does not hold the module the function's configured handler names.

    That keeps the token function's package, which can sign as the GitHub App, off every other
    function, and every other package off the token function.
    """
    handler = str(client.get_function_configuration(FunctionName=function)["Handler"])
    wanted = handler.rpartition(".")[0].replace(".", "/") + ".py"
    if isinstance(source, Location):
        names = set(source.names)
    else:
        with zipfile.ZipFile(io.BytesIO(source)) as archive:
            names = set(archive.namelist())
    brokers = handler.startswith("relay_broker.")
    if wanted not in names:
        raise InputError(f"{function} runs {handler} but the zip holds no {wanted}; not deployed")
    if brokers != (BROKER_MODULE in names) or (brokers and API_MODULE in names):
        raise InputError(f"the zip and {function} are not the same package; not deployed")


def check_url(value: str) -> str:
    parts = urlsplit(value)
    loopback = parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1", "::1")
    if not (parts.scheme == "https" or loopback) or not parts.hostname:
        raise InputError("--check-url must be an https URL")
    return value


def make_client() -> Any:
    options: dict[str, Any] = {"ignore_configured_endpoint_urls": True}
    config = Config(
        connect_timeout=5,
        read_timeout=60,
        retries={"max_attempts": 3, "mode": "standard"},
        **options,
    )
    return boto3.session.Session().client("lambda", config=config)


def wait_updated(client: Any, function: str, wait: float, poll: float) -> dict[str, Any]:
    deadline = time.monotonic() + wait
    while True:
        config: dict[str, Any] = client.get_function_configuration(FunctionName=function)
        status = config.get("LastUpdateStatus")
        if status == "Successful":
            return config
        if status is None:
            raise DeployError("the function reports no LastUpdateStatus, so the update is unknown")
        if status == "Failed":
            raise DeployError(f"the code update failed: {config.get('LastUpdateStatusReasonCode')}")
        if time.monotonic() >= deadline:
            raise DeployError(f"the code update was still {status} after {wait:.0f}s")
        time.sleep(poll)


def probe(url: str) -> Verdict:
    detail = "no answer"
    for attempt in range(CHECK_TRIES):
        if attempt:
            time.sleep(CHECK_PAUSE)
        try:
            with urllib.request.urlopen(url, timeout=CHECK_TIMEOUT) as response:
                status, body = int(response.status), response.read(4096)
        except urllib.error.HTTPError as error:
            status, body = error.code, b""
        except (urllib.error.URLError, OSError):
            continue
        reported = served_version(body) if status == 200 else None
        if reported:
            return Verdict(True, f"HTTP 200, version {reported}")
        detail = f"HTTP {status}" if status != 200 else "HTTP 200 without a version"
    return Verdict(False, detail)


def served_version(body: bytes) -> str | None:
    try:
        found = json.loads(body)
    except ValueError:
        return None
    reported = found.get("version") if isinstance(found, dict) else None
    return reported if isinstance(reported, str) and reported else None


def move_alias(client: Any, function: str, alias: str, version: str, revision: str | None) -> str:
    args: dict[str, Any] = {"FunctionName": function, "Name": alias, "FunctionVersion": version}
    if revision:
        args["RevisionId"] = revision
    moved = client.update_alias(**args)
    return str(moved.get("RevisionId") or "")


def publish(
    client: Any,
    function: str,
    zip_bytes: bytes | Location | None,
    wait: float,
    poll: float,
    expect_sha: str | None = None,
) -> str:
    if isinstance(zip_bytes, Location):
        where = f"s3://{zip_bytes.bucket}/{zip_bytes.key} (version {zip_bytes.version})"
        taken = client.update_function_code(
            FunctionName=function,
            S3Bucket=zip_bytes.bucket,
            S3Key=zip_bytes.key,
            S3ObjectVersion=zip_bytes.version,
        )["CodeSha256"]
        if taken != zip_bytes.sha:
            raise HashMismatchError(
                f"the object {where} holds code with hash {taken}, not the package's "
                f"{zip_bytes.sha}; nothing was published and the alias was not moved. The "
                f"function's latest code is now that code, and its live alias is unchanged. "
                "Run update again"
            )
        print(f"took {zip_bytes.size} bytes from {where}")
        sha = taken
        wait_updated(client, function, wait, poll)
    elif zip_bytes is None:
        sha = wait_updated(client, function, wait, poll)["CodeSha256"]
        if expect_sha is not None and sha != expect_sha:
            raise DeployError(
                f"the function's code changed under the republish ({expect_sha} to {sha})"
            )
    else:
        sha = client.update_function_code(FunctionName=function, ZipFile=zip_bytes)["CodeSha256"]
        print(f"uploaded {len(zip_bytes)} bytes")
        wait_updated(client, function, wait, poll)
    version = str(client.publish_version(FunctionName=function, CodeSha256=sha)["Version"])
    print(f"published version {version}")
    return version


def deploy(
    client: Any,
    function: str,
    alias: str,
    zip_bytes: bytes | Location | None,
    url: str | None,
    wait: float = WAIT_SECONDS,
    poll: float = POLL_SECONDS,
    expect_sha: str | None = None,
) -> str:
    live = client.get_alias(FunctionName=function, Name=alias)
    before = str(live["FunctionVersion"])
    print(f"{alias} is at version {before}")
    if zip_bytes is not None:
        require_handler(client, function, zip_bytes)
    version = publish(client, function, zip_bytes, wait, poll, expect_sha)
    try:
        revision = move_alias(client, function, alias, version, live.get("RevisionId"))
    except Exception as error:
        raise DeployError(
            f"version {version} is published but {alias} was not moved ({failure(error)}); "
            f"{alias} stays at version {before}"
        ) from None
    if url is None:
        return f"{alias} now serves version {version}, no check requested"
    verdict = probe(url)
    if verdict.ok:
        return f"{alias} now serves version {version} ({verdict.detail})"
    try:
        move_alias(client, function, alias, before, revision or None)
    except Exception as error:
        raise DeployError(
            f"version {version} failed the check ({verdict.detail}) and {alias} could not be "
            f"moved back ({failure(error)}); {alias} is still at version {version}"
        ) from None
    raise DeployError(
        f"{alias} is at version {before}; version {version} was rejected ({verdict.detail})"
    )


def parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish the API and move its alias.")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--zip", type=Path, dest="zip_path", help="relay-api.zip to upload")
    source.add_argument(
        "--republish", action="store_true", help="publish the current code and configuration"
    )
    parser.add_argument("--function", required=True, help="Lambda function name")
    parser.add_argument("--alias", default="live")
    parser.add_argument("--check-url", help="the API health URL, requested after the move")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    refuse_ambient_endpoints(os.environ)
    if not args.function.strip():
        raise InputError("--function must not be empty")
    zip_bytes = check_zip(args.zip_path) if args.zip_path else None
    url = check_url(args.check_url) if args.check_url else None
    client = make_client()
    if args.dry_run:
        live = client.get_alias(FunctionName=args.function, Name=args.alias)
        print(f"{args.alias} is at version {live['FunctionVersion']}")
        if zip_bytes is not None:
            require_handler(client, args.function, zip_bytes)
        what = f"upload {len(zip_bytes)} bytes" if zip_bytes is not None else "upload nothing"
        print(f"would {what}, publish a version, and move {args.alias}")
        print("dry run, nothing changed")
        return 0
    try:
        print(deploy(client, args.function, args.alias, zip_bytes, url))
    except DeployError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    try:
        return run(parse(argv))
    except InputError as error:
        print(error, file=sys.stderr)
        return 2
    except ParamValidationError:
        print("the AWS client refused a value as malformed", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"deploy failed: {failure(error)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
