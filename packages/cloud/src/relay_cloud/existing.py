"""Looking for a relay deployment that is already in the account, and whose it is.

Read-only. A deployment is this command's own when the state bucket derived from the account,
region and prefix holds the settings file this command writes, and, once the platform state
exists, that state names everything found. Anything else is someone else's and is left alone.
"""

from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.settings import MARKER, Settings

PARAMETER_PATH = "/relay/"
MISSING = {"ResourceNotFoundException", "ResourceNotFound", "NoSuchEntity", "404"}


@dataclass(frozen=True)
class Found:
    parameters: list[str] = field(default_factory=list)
    function: str | None = None
    table: str | None = None
    role: str | None = None

    @property
    def names(self) -> list[str]:
        return [*self.parameters, *(n for n in (self.function, self.table, self.role) if n)]

    def __bool__(self) -> bool:
        return bool(self.names)

    def describe(self) -> str:
        parts = []
        if self.parameters:
            shown = ", ".join(self.parameters[:3]) + (", ..." if len(self.parameters) > 3 else "")
            parts.append(f"parameters under {PARAMETER_PATH} ({shown})")
        if self.function:
            parts.append(f"the function {self.function}")
        if self.table:
            parts.append(f"the table {self.table}")
        if self.role:
            parts.append(f"the IAM role {self.role}")
        return ", ".join(parts)


def _denied(service: str, error: Exception) -> CloudError:
    code = error.response.get("Error", {}).get("Code") if isinstance(error, ClientError) else None
    return CloudError(
        f"I couldn't look for an existing deployment, because {service} answered "
        f"{code or type(error).__name__}. I changed nothing. Allow the profile to read {service} "
        "and run me again; I won't go on without looking."
    )


def _exists(call: Any, name: str, service: str) -> str | None:
    try:
        call(name)
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in MISSING:
            return None
        raise _denied(service, error) from None
    except BotoCoreError as error:
        raise _denied(service, error) from None
    return name


def _parameters(ssm: Any) -> list[str]:
    """Pages until something is found or the pages end; a page can be empty and have a next."""
    token: str | None = None
    while True:
        options: dict[str, Any] = {"Path": PARAMETER_PATH, "Recursive": True, "MaxResults": 10}
        if token:
            options["NextToken"] = token
        try:
            page = ssm.get_parameters_by_path(**options)
        except (ClientError, BotoCoreError) as error:
            raise _denied("SSM", error) from None
        names = [str(p["Name"]) for p in page.get("Parameters", [])]
        token = page.get("NextToken")
        if names or not token:
            return names


def look(connection: Connection, prefix: str) -> Found:
    ssm, lam, ddb, iam = (connection.client(s) for s in ("ssm", "lambda", "dynamodb", "iam"))
    return Found(
        parameters=_parameters(ssm),
        function=_exists(lambda n: lam.get_function(FunctionName=n), f"{prefix}-api", "Lambda"),
        table=_exists(lambda n: ddb.describe_table(TableName=n), f"{prefix}-main", "DynamoDB"),
        role=_exists(lambda n: iam.get_role(RoleName=n), f"{prefix}-api", "IAM"),
    )


def made_here(settings: Settings | None, account: str, region: str, prefix: str) -> bool:
    return (
        settings is not None
        and settings.created_by == MARKER
        and (settings.account, settings.region, settings.name_prefix) == (account, region, prefix)
    )


def refuse_if_not_ours(
    found: Found,
    settings: Settings | None,
    state: str | None,
    target: tuple[str, str, str],
) -> None:
    if not found:
        return
    account = target[0]
    if not made_here(settings, *target):
        raise CloudError(
            f"Account {account} already has a relay deployment that this command didn't "
            f"make: {found.describe()}. I changed nothing. I won't touch it. "
            "To set up another one, use another account, or use a different --name-prefix "
            "if only the function, table or role names collide."
        )
    unrecorded = [name for name in found.names if state is not None and name not in state]
    if unrecorded:
        raise CloudError(
            f"An earlier run of this command was stopped after it created {', '.join(unrecorded)} "
            "but before OpenTofu recorded it, so I can't treat it as mine yet. "
            "I changed nothing and I won't adopt or delete it. Delete it yourself, in the AWS "
            "console or CLI, if it holds nothing you need, and run me again."
        )
