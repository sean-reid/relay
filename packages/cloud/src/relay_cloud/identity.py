"""Who the profile is, and the IAM user or role that the controller role will trust."""

import re
from dataclasses import dataclass
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError

_ARN = re.compile(r"^arn:(aws[a-z-]*):(iam|sts)::([0-9]{12}):(.+)$")


@dataclass(frozen=True)
class Identity:
    account: str
    caller_arn: str
    principal_arn: str


def _explain(error: Exception) -> str:
    if isinstance(error, ClientError):
        return str(error.response.get("Error", {}).get("Code", "an error"))
    return type(error).__name__


def _principal(iam: Any, kind: str, rest: str, arn: str) -> str:
    if kind == "iam" and rest == "root":
        raise CloudError(
            "This profile is the account's root user, which I won't use. "
            "Sign in as an IAM user or an SSO role with --profile and run the command again."
        )
    if kind == "iam" and rest.startswith("user/"):
        return arn
    if kind == "sts" and rest.startswith("assumed-role/"):
        name = rest.split("/")[1]
        try:
            return str(iam.get_role(RoleName=name)["Role"]["Arn"])
        except (ClientError, BotoCoreError) as error:
            raise CloudError(
                f"This profile is the role {name}, and I need its full ARN, which includes its path. "
                f"IAM refused the lookup ({_explain(error)}). "
                "Allow iam:GetRole on the role, or use a profile for an IAM user."
            ) from None
    raise CloudError(
        f"I can't use {arn} as the person who runs relay. "
        "Use a profile for an IAM user or an assumed role."
    )


def resolve(connection: Connection) -> Identity:
    try:
        caller = connection.client("sts").get_caller_identity()
    except (ClientError, BotoCoreError) as error:
        raise CloudError(
            f"AWS did not accept this profile ({_explain(error)}). "
            "Check the profile name and sign in again, for example with aws sso login."
        ) from None
    arn = str(caller["Arn"])
    match = _ARN.match(arn)
    if match is None:
        raise CloudError(f"I can't read the identity {arn}. Use a profile for an IAM user or role.")
    _, kind, _, rest = match.groups()
    principal = _principal(connection.client("iam"), kind, rest, arn)
    return Identity(account=str(caller["Account"]), caller_arn=arn, principal_arn=principal)


def current_account(connection: Connection) -> str:
    try:
        return str(connection.client("sts").get_caller_identity()["Account"])
    except (ClientError, BotoCoreError) as error:
        raise CloudError(
            f"AWS stopped accepting this profile ({_explain(error)}). I changed nothing. "
            "Sign in again and run me again."
        ) from None
