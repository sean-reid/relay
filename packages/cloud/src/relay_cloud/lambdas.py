"""Moving one Lambda function to this checkout's package: publish it, move the live alias, check
the function, and move the alias back when the check fails. scripts/deploy_api.py does the first
two, with its own health probe and rollback for a function that has a URL."""

import base64
import contextlib
import hashlib
import http.client
import importlib
import io
import json
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    CredentialRetrievalError,
    EndpointConnectionError,
    HTTPClientError,
    NoCredentialsError,
    PartialCredentialsError,
    ReadTimeoutError,
    TokenRetrievalError,
)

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
    revision: str = ""


def package_sha(path: Path) -> str:
    """The code hash Lambda reports for a zip: the base64 of its SHA-256."""
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            sha.update(block)
    return base64.b64encode(sha.digest()).decode()


def served(lam: Any, function: str) -> Served:
    try:
        alias = lam.get_alias(FunctionName=function, Name=ALIAS)
        config = lam.get_function_configuration(FunctionName=function, Qualifier=ALIAS)
        return Served(
            str(alias["FunctionVersion"]),
            str(config["CodeSha256"]),
            str(alias.get("RevisionId", "")),
        )
    except (ClientError, BotoCoreError, KeyError):
        raise CloudError(
            f"I couldn't read which version of {function} its live alias serves. Run "
            "`uv run relay-cloud update` again to look again."
        ) from None


def served_or_none(lam: Any, function: str) -> Served | None:
    """What the live alias serves, None when the function or the alias is not there yet, as an
    install that was cut short leaves it."""
    try:
        return served(lam, function)
    except CloudError:
        pass
    try:
        lam.get_alias(FunctionName=function, Name=ALIAS)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return None
    except BotoCoreError:
        pass
    raise CloudError(
        f"I couldn't read which version of {function} its live alias serves. Run "
        "`uv run relay-cloud update` again to look again."
    )


@contextmanager
def deploy_script(root: Path) -> Iterator[ModuleType]:
    scripts = str(root / "scripts")
    sys.path.insert(0, scripts)
    try:
        yield importlib.import_module("deploy_api")
    finally:
        sys.path.remove(scripts)


class UnaskedError(Exception):
    """A check could not be made: the network, throttling or permissions stopped the question."""


def _code(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code") or "ClientError")
    return type(error).__name__


def _settled(lam: Any, function: str) -> str | None:
    try:
        config = lam.get_function_configuration(FunctionName=function, Qualifier=ALIAS)
    except (ClientError, BotoCoreError) as error:
        raise UnaskedError(f"I couldn't read its state ({_code(error)})") from None
    state, status = config.get("State"), config.get("LastUpdateStatus")
    if state not in (None, "Active") or status not in (None, "Successful"):
        return f"it reports state {state} and last update {status}"
    return None


def _token(lam: Any, function: str) -> str | None:
    """The request for a run that does not exist cannot issue a token or write a counter. A
    working function answers it with the refusal it gives when it read the table and found none."""
    try:
        reply = lam.invoke(
            FunctionName=function,
            Qualifier=ALIAS,
            Payload=json.dumps({"run_id": CHECK_RUN}).encode(),
        )
        raw = reply["Payload"].read()
    except (ClientError, BotoCoreError, KeyError) as error:
        raise UnaskedError(f"I couldn't invoke it ({_code(error)})") from None
    if reply.get("FunctionError"):
        return "it raised an error"
    try:
        body = json.loads(raw or b"null")
    except ValueError:
        return "it answered something that is not JSON"
    if body != {"refused": "no_run"}:
        return f"it answered {json.dumps(body)[:80]}, not a refusal for a run that does not exist"
    return None


def _health(url: str | None) -> str | None:
    if url is None:
        return None
    try:
        with urllib.request.urlopen(url, timeout=HEALTH_SECONDS) as reply:
            body = reply.read(4096)
    except urllib.error.HTTPError as error:
        return f"/health answered HTTP {error.code}"
    except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
        raise UnaskedError(f"I couldn't reach /health ({type(error).__name__})") from None
    try:
        found = json.loads(body)
    except ValueError:
        found = None
    if not (isinstance(found, dict) and isinstance(found.get("version"), str) and found["version"]):
        return "/health answered 200 without a version"
    return None


def checked(
    lam: Any, resource: str, function: str, url: str | None, *, tries: int = 3, pause: float = 2.0
) -> str | None:
    """What is wrong with a function's live version, None when it passes. A question that
    could not be asked is tried again after a pause, and raises UnaskedError when it still fails."""
    for attempt in range(tries):
        try:
            if resource == "broker":
                return _token(lam, function)
            if resource == "api":
                return _health(url)
            return _settled(lam, function)
        except UnaskedError:
            if attempt == tries - 1:
                raise
            time.sleep(pause)
    return None


def _where(lam: Any, function: str) -> str:
    try:
        return f"serves version {served(lam, function).version}"
    except CloudError:
        return "serves a version I couldn't read"


def back(connection: Connection, function: str, version: str, revision: str | None = None) -> None:
    """Moves the live alias to `version`, and only if it is still the revision this run left it
    at, so another deploy's alias is not overwritten."""
    named = {"RevisionId": revision} if revision else {}
    try:
        connection.client("lambda").update_alias(
            FunctionName=function, Name=ALIAS, FunctionVersion=version, **named
        )
    except (ClientError, BotoCoreError) as error:
        code = (
            error.response.get("Error", {}).get("Code")
            if isinstance(error, ClientError)
            else type(error).__name__
        )
        if code == "PreconditionFailedException":
            raise CloudError(
                f"{function}'s live alias was moved by something else after I moved it, so I "
                f"left it where it is. Look at it with: aws lambda get-alias --function-name "
                f"{function} --name {ALIAS}"
            ) from None
        raise CloudError(
            f"I couldn't move {function} back to version {version} ({code}). Move it yourself "
            f"with: aws lambda update-alias --function-name {function} --name {ALIAS} "
            f"--function-version {version}"
        ) from None


def _source(script: ModuleType, package: Path | None, location: tuple[str, str, str] | None) -> Any:
    """What the deploy script is given: the package at its S3 location, whose size, zip and
    handler it checks on the local copy, or the republish of the code the function has."""
    if package is None:
        return None
    if location is None:
        return script.check_zip(package)
    return script.check_package(package, *location)


CONNECTION = (
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    HTTPClientError,
    ReadTimeoutError,
)
SIGN_IN = (
    NoCredentialsError,
    PartialCredentialsError,
    CredentialRetrievalError,
    TokenRetrievalError,
)


def _plain(error: Exception) -> str:
    """What stopped a move, in a sentence without a trailing full stop or a URL."""
    if isinstance(error, ClientError):
        return f"AWS answered {error.response.get('Error', {}).get('Code') or 'an error'}"
    if isinstance(error, CONNECTION):
        return "the connection to AWS closed or timed out before it answered"
    if isinstance(error, SIGN_IN):
        return "your AWS credentials are missing or expired, so sign in again"
    if isinstance(error, BotoCoreError):
        return f"the AWS client stopped with {type(error).__name__}"
    text = str(getattr(error, "args", [""])[0] or type(error).__name__)
    return text.rstrip(".")


def _drop_object(connection: Connection, location: tuple[str, str, str]) -> None:
    """Deletes the version Lambda took the wrong code from, so the next run uploads the package
    again. Without a copy that has the same size and hash, nothing else would tell it from a good
    one."""
    bucket, key, version = location
    with contextlib.suppress(ClientError, BotoCoreError):
        connection.client("s3").delete_object(Bucket=bucket, Key=key, VersionId=version)


def _raced(error: Exception) -> bool:
    return "PreconditionFailed" in f"{type(error).__name__} {error}"


def move(
    connection: Connection,
    root: Path,
    function: str,
    package: Path | None,
    *,
    url: str | None,
    check: Check | None,
    location: tuple[str, str, str] | None = None,
) -> Served:
    """Puts the package on the function, or with no package publishes its current code and
    settings again, and returns what its alias serves now. A failed probe or check leaves the
    alias where it was and raises MoveFailedError."""
    lam = connection.client("lambda")
    before = served(lam, function)
    expect = republish.require_sound(connection, function) if package is None else None
    with deploy_script(root) as script:
        try:
            zipped = _source(script, package, location)
            with contextlib.redirect_stdout(io.StringIO()):
                script.deploy(lam, function, ALIAS, zipped, url, expect_sha=expect)
        except Exception as error:
            if isinstance(error, script.HashMismatchError) and location is not None:
                _drop_object(connection, location)
            if _raced(error):
                raise MoveFailedError(
                    f"The live alias of {function} was changed by something else while I was "
                    "moving it. Another update, or a deploy, may be running. I left the alias as "
                    "it is. Wait for the other one to finish, then run "
                    "`uv run relay-cloud update` again."
                ) from None
            raise MoveFailedError(
                f"{function} did not take the new package: {_plain(error)}. "
                f"It {_where(lam, function)}; it served version {before.version} before."
            ) from None
    now = served(lam, function)
    try:
        problem = check() if check else None
    except UnaskedError as error:
        problem = f"it could not be checked: {error}"
    if problem is None:
        return now
    try:
        back(connection, function, before.version, now.revision)
    except CloudError as error:
        raise MoveFailedError(
            f"{function} took the new package, version {now.version}, and then failed its "
            f"check: {problem}. {error}"
        ) from None
    raise MoveFailedError(
        f"{function} failed its check on the new package, version {now.version}: {problem}. "
        f"I moved its live alias back to version {before.version}."
    )
