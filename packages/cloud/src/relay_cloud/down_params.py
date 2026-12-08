"""The parameters in Parameter Store that the platform's state does not hold, removed by exact
name from a fixed list and never by a wildcard."""

from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import provider_key
from relay_cloud.errors import CloudError
from relay_cloud.github_params import ID_PARAMETER, KEY_PARAMETER

PATH = "/relay/"
STACK_PATHS = ("/relay/config/", "/relay/host/")
SECRETS = (
    provider_key.PARAMETER,
    "/relay/secrets/typesafe-api-key",
    "/relay/secrets/pushover-api-token",
    "/relay/secrets/pushover-user-key",
)
APP = (ID_PARAMETER, KEY_PARAMETER)
BATCH = 10


def names(ssm: Any) -> list[str]:
    """Every parameter under /relay/, by name. Values are never read."""
    found: list[str] = []
    try:
        for page in ssm.get_paginator("get_parameters_by_path").paginate(
            Path=PATH, Recursive=True, PaginationConfig={"PageSize": 10}
        ):
            found += [str(p["Name"]) for p in page.get("Parameters", [])]
    except (ClientError, BotoCoreError):
        raise CloudError(
            "I couldn't list the parameters under /relay/ in Parameter Store. Allow "
            "ssm:GetParametersByPath and run me again."
        ) from None
    return found


def removable(keep_app_key: bool) -> list[str]:
    return [*SECRETS, *([] if keep_app_key else APP)]


def remove(ssm: Any, keep_app_key: bool) -> list[str]:
    """The names that were there and are now gone. The stack's own parameters are gone by now;
    if any remain, the secrets may belong to another install in this account and are left."""
    present = names(ssm)
    stack = [n for n in present if n.startswith(STACK_PATHS)]
    if stack:
        raise CloudError(
            f"There are still parameters under {' and '.join(STACK_PATHS)} "
            f"({', '.join(stack[:3])}{', ...' if len(stack) > 3 else ''}). The removal did not "
            "make them, so the keys under /relay/secrets/ may belong to whatever did, and I left "
            "them. If those parameters are left from this install, delete them and run me "
            "again. If they are another install's, delete the keys you want gone yourself, "
            "and I will not touch them."
        )
    wanted = [n for n in removable(keep_app_key) if n in present]
    for start in range(0, len(wanted), BATCH):
        try:
            ssm.delete_parameters(Names=wanted[start : start + BATCH])
        except (ClientError, BotoCoreError):
            raise CloudError(
                "Parameter Store would not delete the keys under /relay/secrets/. Allow "
                "ssm:DeleteParameters and run me again."
            ) from None
    return wanted
