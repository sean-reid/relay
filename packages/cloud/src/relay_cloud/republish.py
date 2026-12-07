"""Putting a change to the API function's settings live. The live alias serves a published
version, so a new environment reaches the API only after the version is published again and the
alias moves to it: scripts/deploy_api.py does that, with its health check and its rollback."""

import importlib
import sys
from pathlib import Path
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError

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


def run(connection: Connection, root: Path, function: str, health_url: str | None) -> str:
    """Publishes the function's current code and settings and moves the live alias to them."""
    scripts = str(root / "scripts")
    sys.path.insert(0, scripts)
    try:
        deploy_api = importlib.import_module("deploy_api")
        return str(
            deploy_api.deploy(connection.client("lambda"), function, ALIAS, None, health_url)
        )
    except Exception as error:
        raise CloudError(
            f"I couldn't put the API's new settings live ({type(error).__name__}: "
            f"{getattr(error, 'args', [''])[0]}). The settings are applied; the live API still "
            "serves the old ones. Run me again and I'll try again."
        ) from None
    finally:
        sys.path.remove(scripts)
