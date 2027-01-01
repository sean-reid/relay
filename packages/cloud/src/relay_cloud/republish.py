"""Putting a change to the API function's settings live. The live alias serves a published
version, so a new environment reaches the API only after the version is published again and the
alias moves to it: scripts/deploy_api.py does that, with its health check and its rollback."""

import importlib
import sys
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.source import Source
from relay_domain.commandline import from_checkout

ALIAS = "live"


def _environment(lam: Any, function: str, qualifier: str | None) -> dict[str, str]:
    options = {"Qualifier": qualifier} if qualifier else {}
    config = lam.get_function_configuration(FunctionName=function, **options)
    return dict(config.get("Environment", {}).get("Variables", {}))


def pending(connection: Connection, function: str) -> bool:
    """Whether the live alias serves an environment other than the function's current one."""
    lam = connection.client("lambda")
    try:
        return _environment(lam, function, None) != _environment(lam, function, ALIAS)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return False
        raise CloudError(
            f"I couldn't read the settings {function} serves. Run me again to look again."
        ) from None
    except BotoCoreError:
        raise CloudError(
            f"I couldn't read the settings {function} serves. Run me again to look again."
        ) from None


def _sha(lam: Any, function: str, qualifier: str | None) -> str:
    options = {"Qualifier": qualifier} if qualifier else {}
    return str(lam.get_function_configuration(FunctionName=function, **options)["CodeSha256"])


def rejected(connection: Connection, function: str) -> bool:
    """Whether the function's latest code is not the code its live alias serves."""
    lam = connection.client("lambda")
    try:
        return _sha(lam, function, None) != _sha(lam, function, ALIAS)
    except (ClientError, BotoCoreError):
        raise CloudError(f"I couldn't read the code {function} serves. Run me again.") from None


def require_sound(
    connection: Connection, function: str, stands: str = "I changed nothing."
) -> str | None:
    """The code's hash when the function's latest code is the code the live alias serves, None
    when there is no function yet. Publishing the latest code of a function whose last code
    deploy was rejected would put the rejected code live."""
    lam = connection.client("lambda")
    try:
        latest, live = _sha(lam, function, None), _sha(lam, function, ALIAS)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return None
        raise CloudError(f"I couldn't read the code {function} serves. Run me again.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't read the code {function} serves. Run me again.") from None
    if latest != live:
        raise CloudError(
            f"The latest code of {function} is not the code its live alias serves, which is what "
            "a code deploy that failed its check leaves behind. Publishing the new settings now "
            f"would put that code live. {stands} Deploy the API again first, with "
            f"`{from_checkout('cloud update')}`, and then run me again."
        )
    return latest


def run(
    connection: Connection,
    source: Source,
    function: str,
    health_url: str | None,
    stands: str = "I changed nothing.",
) -> str:
    """Publishes the function's current code and settings and moves the live alias to them."""
    sha = require_sound(connection, function, stands)
    scripts = str(source.scripts)
    sys.path.insert(0, scripts)
    try:
        deploy_api = importlib.import_module("deploy_api")
        return str(
            deploy_api.deploy(
                connection.client("lambda"), function, ALIAS, None, health_url, expect_sha=sha
            )
        )
    except Exception as error:
        raise CloudError(
            f"I couldn't put the API's new settings live ({type(error).__name__}: "
            f"{getattr(error, 'args', [''])[0]}). The settings are applied; the live API still "
            "serves the old ones. Run me again and I'll try again."
        ) from None
    finally:
        sys.path.remove(scripts)
