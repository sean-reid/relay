"""Publish the packaged API to its Lambda function and move the live alias to it.

    uv run python scripts/deploy_api.py --zip dist/relay-api.zip --function NAME
        [--alias live] [--dry-run]

Credentials and region come from the standard AWS chain. Exit 2 is bad input, 1 is a failed
deploy. A failure after the version was published leaves the alias, and so the old code, live.
"""

import argparse
import os
import sys
import time
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ParamValidationError

from deploy_dashboard import InputError, failure, refuse_ambient_endpoints

SIZE_LIMIT = 45 * 1024 * 1024
POLL_SECONDS = 2.0
WAIT_SECONDS = 120.0


class DeployError(Exception):
    pass


def check_zip(path: Path) -> bytes:
    if not path.is_file():
        raise InputError(f"{path} is not a file; run scripts/package-api.sh")
    size = path.stat().st_size
    if size > SIZE_LIMIT:
        raise InputError(f"{path} is {size} bytes, over the {SIZE_LIMIT} byte limit")
    if not zipfile.is_zipfile(path):
        raise InputError(f"{path} is not a zip")
    return path.read_bytes()


def make_client() -> Any:
    options: dict[str, Any] = {"ignore_configured_endpoint_urls": True}
    config = Config(
        connect_timeout=5,
        read_timeout=60,
        retries={"max_attempts": 3, "mode": "standard"},
        **options,
    )
    return boto3.session.Session().client("lambda", config=config)


def wait_updated(client: Any, function: str, wait: float, poll: float) -> None:
    deadline = time.monotonic() + wait
    while True:
        config = client.get_function_configuration(FunctionName=function)
        status = config.get("LastUpdateStatus", "Successful")
        if status == "Successful":
            return
        if status == "Failed":
            raise DeployError(f"the code update failed: {config.get('LastUpdateStatusReasonCode')}")
        if time.monotonic() >= deadline:
            raise DeployError(f"the code update was still {status} after {wait:.0f}s")
        time.sleep(poll)


def deploy(
    client: Any, zip_bytes: bytes, function: str, alias: str, wait: float, poll: float
) -> str:
    live = client.get_alias(FunctionName=function, Name=alias)
    print(f"{alias} is at version {live['FunctionVersion']}")
    updated = client.update_function_code(FunctionName=function, ZipFile=zip_bytes)
    print(f"uploaded {len(zip_bytes)} bytes")
    wait_updated(client, function, wait, poll)
    published = client.publish_version(FunctionName=function, CodeSha256=updated["CodeSha256"])
    version = published["Version"]
    print(f"published version {version}")
    try:
        client.update_alias(
            FunctionName=function,
            Name=alias,
            FunctionVersion=version,
            RevisionId=live["RevisionId"],
        )
    except Exception as error:
        raise DeployError(
            f"version {version} is published but {alias} was not moved ({failure(error)}); "
            f"{alias} stays at version {live['FunctionVersion']}"
        ) from None
    return str(version)


def parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish the packaged API and move its alias.")
    parser.add_argument("--zip", type=Path, required=True, dest="zip_path", help="relay-api.zip")
    parser.add_argument("--function", required=True, help="Lambda function name")
    parser.add_argument("--alias", default="live")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    refuse_ambient_endpoints(os.environ)
    if not args.function.strip():
        raise InputError("--function must not be empty")
    zip_bytes = check_zip(args.zip_path)
    client = make_client()
    if args.dry_run:
        live = client.get_alias(FunctionName=args.function, Name=args.alias)
        print(f"{args.alias} is at version {live['FunctionVersion']}")
        print(f"would upload {len(zip_bytes)} bytes, publish a version, and move {args.alias}")
        print("dry run, nothing changed")
        return 0
    try:
        version = deploy(client, zip_bytes, args.function, args.alias, WAIT_SECONDS, POLL_SECONDS)
    except DeployError as error:
        print(error, file=sys.stderr)
        return 1
    print(f"{args.alias} now serves version {version}")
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
