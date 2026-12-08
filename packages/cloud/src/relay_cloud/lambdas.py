"""Moving one Lambda function to this checkout's package: publish it, move the live alias, check
the function, and move the alias back when the check fails. scripts/deploy_api.py does the first
two, with its own health probe and rollback for a function that has a URL."""

import base64
import hashlib
import importlib
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import republish
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError

ALIAS = republish.ALIAS
CHECK_RUN = "relay-update-check"
HEALTH_SECONDS = 10

Check = Callable[[], str | None]


class MoveFailedError(CloudError):
    """A function did not take the package, or took it and failed its check. Whatever could be put
    back was; the message says where the function stands."""


@dataclass(frozen=True)
class Served:
    version: str
    sha: str


def package_sha(path: Path) -> str:
    """The code hash Lambda reports for a zip: the base64 of its SHA-256."""
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    return base64.b64encode(sha.digest()).decode()


def served(lam: Any, function: str) -> Served:
    try:
        version = str(lam.get_alias(FunctionName=function, Name=ALIAS)["FunctionVersion"])
        config = lam.get_function_configuration(FunctionName=function, Qualifier=ALIAS)
        return Served(version, str(config["CodeSha256"]))
    except (ClientError, BotoCoreError, KeyError):
        raise CloudError(
            f"I couldn't read which version of {function} its live alias serves. Run "
            "`uv run relay-cloud update` again to look again."
        ) from None


@contextmanager
def deploy_script(root: Path) -> Iterator[ModuleType]:
    scripts = str(root / "scripts")
    sys.path.insert(0, scripts)
    try:
        yield importlib.import_module("deploy_api")
    finally:
        sys.path.remove(scripts)


def settled(lam: Any, function: str) -> str | None:
    """What is wrong with the live version's state, None when it is active and its last update
    went through."""
    try:
        config = lam.get_function_configuration(FunctionName=function, Qualifier=ALIAS)
    except (ClientError, BotoCoreError):
        return "I couldn't read its state"
    state, status = config.get("State"), config.get("LastUpdateStatus")
    if state not in (None, "Active") or status not in (None, "Successful"):
        return f"it reports state {state} and last update {status}"
    return None


def token_answers(lam: Any, function: str) -> str | None:
    """What is wrong with the token function, None when it answers a request for a run that does
    not exist with the refusal only a working function gives: it read the table and found none.
    The request cannot issue a token or write a counter."""
    try:
        reply = lam.invoke(
            FunctionName=function,
            Qualifier=ALIAS,
            Payload=json.dumps({"run_id": CHECK_RUN}).encode(),
        )
        body = json.loads(reply["Payload"].read() or b"null")
    except (ClientError, BotoCoreError, ValueError, KeyError):
        return "I couldn't invoke it"
    if reply.get("FunctionError"):
        return "it raised an error"
    if body != {"refused": "no_run"}:
        return f"it answered {json.dumps(body)[:80]}, not a refusal for a run that does not exist"
    return None


def served_version(url: str) -> str | None:
    """The version the API's /health reports, None when it does not answer 200 with one."""
    try:
        with urllib.request.urlopen(url, timeout=HEALTH_SECONDS) as reply:
            body, status = reply.read(4096), int(reply.status)
    except (urllib.error.URLError, OSError):
        return None
    if status != 200:
        return None
    try:
        found = json.loads(body)
    except ValueError:
        return None
    version = found.get("version") if isinstance(found, dict) else None
    return version if isinstance(version, str) and version else None


def _where(lam: Any, function: str) -> str:
    try:
        return f"serves version {served(lam, function).version}"
    except CloudError:
        return "serves a version I couldn't read"


def back(connection: Connection, function: str, version: str) -> None:
    try:
        connection.client("lambda").update_alias(
            FunctionName=function, Name=ALIAS, FunctionVersion=version
        )
    except (ClientError, BotoCoreError) as error:
        code = (
            error.response.get("Error", {}).get("Code")
            if isinstance(error, ClientError)
            else type(error).__name__
        )
        raise CloudError(
            f"I couldn't move {function} back to version {version} ({code}). Move it yourself "
            f"with: aws lambda update-alias --function-name {function} --name {ALIAS} "
            f"--function-version {version}"
        ) from None


def move(
    connection: Connection,
    root: Path,
    function: str,
    package: Path | None,
    *,
    url: str | None,
    check: Check | None,
    description: str | None = None,
) -> str:
    """Puts the package on the function, or with no package publishes its current code and
    settings again, and returns the version its alias serves now. A failed probe or check leaves
    the alias where it was and raises MoveFailedError."""
    lam = connection.client("lambda")
    before = served(lam, function)
    expect = republish.require_sound(connection, function) if package is None else None
    with deploy_script(root) as script:
        try:
            zipped = script.check_zip(package) if package else None
            script.deploy(
                lam, function, ALIAS, zipped, url, expect_sha=expect, description=description
            )
        except Exception as error:
            raise MoveFailedError(
                f"{function} did not take the new package: {getattr(error, 'args', [''])[0]}. "
                f"It {_where(lam, function)}; it served version {before.version} before."
            ) from None
    now = served(lam, function)
    problem = check() if check else None
    if problem is None:
        return now.version
    try:
        back(connection, function, before.version)
    except CloudError as error:
        raise MoveFailedError(
            f"{function} took the new package, version {now.version}, and then failed its "
            f"check: {problem}. {error}"
        ) from None
    raise MoveFailedError(
        f"{function} failed its check on the new package, version {now.version}: {problem}. "
        f"I moved its live alias back to version {before.version}."
    )
