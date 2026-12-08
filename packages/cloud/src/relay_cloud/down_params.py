"""The parameters in Parameter Store that the platform's state does not hold, removed by exact
name from a fixed list and never by a wildcard."""

from dataclasses import dataclass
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


@dataclass(frozen=True)
class Removed:
    gone: list[str]
    foreign: list[str]
    kept: list[str]

    def refusal(self) -> str:
        """What the owner does when parameters of the stack remain: they delete those, and a
        rerun removes the keys and finishes."""
        listed = " ".join(self.foreign)
        stay = f" The keys that stay because of them: {', '.join(self.kept)}." if self.kept else ""
        return (
            f"Parameters under {' and '.join(STACK_PATHS)} remain, and this removal did not make "
            f"them: {', '.join(self.foreign)}.{stay} Delete them with `aws ssm delete-parameters "
            f"--names {listed}` and run `uv run relay-cloud down` again, which then removes the "
            "keys and finishes. I kept the state bucket and the marker."
        )


def remove(ssm: Any, keep_app_key: bool) -> Removed:
    """The keys that are gone. The stack's own parameters are gone by now; if any remain, the
    secrets may be another install's and are left, and the parameters are named."""
    present = names(ssm)
    stack = [n for n in present if n.startswith(STACK_PATHS)]
    wanted = [n for n in removable(keep_app_key) if n in present]
    if stack:
        return Removed([], stack, wanted)
    for start in range(0, len(wanted), BATCH):
        try:
            ssm.delete_parameters(Names=wanted[start : start + BATCH])
        except (ClientError, BotoCoreError):
            raise CloudError(
                "Parameter Store would not delete the keys under /relay/secrets/. Allow "
                "ssm:DeleteParameters and run me again."
            ) from None
    return Removed(wanted, [], [])
