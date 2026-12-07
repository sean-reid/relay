"""Looking for a relay deployment that is already in the account, and whose it is.

Read-only. A deployment is this command's own when the state bucket derived from the account,
region and prefix holds the settings file this command writes, and, once the platform state
exists, that state names everything found. Anything else is left alone.

A function, table, role, user pool, HTTP API or distribution that the state does not hold stops
the run. Making it again would fail on the name of the first three, and would make a second one of
the others, whose names are not unique. The name is all that is known of them, so they are never
called relay's, only named.
"""

import json
from dataclasses import dataclass, field
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.github_params import ID_PARAMETER, KEY_PARAMETER
from relay_cloud.settings import MARKER, Settings

PARAMETER_PATH = "/relay/"
MISSING = {"ResourceNotFoundException", "ResourceNotFound", "NoSuchEntity", "404"}
KEYS = {
    "aws_lambda_function": ("function_name", "the function"),
    "aws_dynamodb_table": ("name", "the table"),
    "aws_iam_role": ("name", "the IAM role"),
    "aws_cognito_user_pool": ("id", "the user pool"),
    "aws_apigatewayv2_api": ("id", "the HTTP API"),
    "aws_cloudfront_distribution": ("id", "the distribution"),
}
SEVERAL = ("aws_cognito_user_pool", "aws_apigatewayv2_api", "aws_cloudfront_distribution")


@dataclass(frozen=True)
class Found:
    parameters: list[str] = field(default_factory=list)
    function: str | None = None
    table: str | None = None
    role: str | None = None
    pools: dict[str, str] = field(default_factory=dict)
    apis: dict[str, str] = field(default_factory=dict)
    distributions: dict[str, str] = field(default_factory=dict)

    def owned(self) -> list[tuple[str, str, str]]:
        """(type, the key the state records it by, how to say it) for everything but parameters."""
        found = [
            ("aws_lambda_function", self.function, f"the function {self.function}"),
            ("aws_dynamodb_table", self.table, f"the table {self.table}"),
            ("aws_iam_role", self.role, f"the IAM role {self.role}"),
        ]
        out = [(kind, key, label) for kind, key, label in found if key]
        for kind, things in zip(SEVERAL, (self.pools, self.apis, self.distributions), strict=True):
            noun = KEYS[kind][1]
            out += [(kind, ident, f"{noun} {name} ({ident})") for ident, name in things.items()]
        return out

    def __bool__(self) -> bool:
        return bool(self.parameters or self.owned())

    def describe(self) -> str:
        parts = []
        if self.parameters:
            shown = ", ".join(self.parameters[:3]) + (", ..." if len(self.parameters) > 3 else "")
            parts.append(f"parameters under {PARAMETER_PATH} ({shown})")
        parts += [label for _, _, label in self.owned()]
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


def _named(
    client: Any, operation: str, items: list[str], service: str, ident: str, name: str, wanted: str
) -> dict[str, str]:
    """Every item the paginated listing returns whose name is exactly the wanted one, by id."""
    found: dict[str, str] = {}
    try:
        options: dict[str, Any] = {"MaxResults": 60} if operation == "list_user_pools" else {}
        for page in client.get_paginator(operation).paginate(**options):
            node: Any = page
            for step in items:
                node = node.get(step, {}) if isinstance(node, dict) else {}
            for item in node if isinstance(node, list) else []:
                if item.get(name) == wanted:
                    found[str(item[ident])] = wanted
    except (ClientError, BotoCoreError) as error:
        raise _denied(service, error) from None
    return found


APP_PARAMETERS = {ID_PARAMETER, KEY_PARAMETER}


def look(connection: Connection, prefix: str) -> Found:
    ssm, lam, ddb, iam = (connection.client(s) for s in ("ssm", "lambda", "dynamodb", "iam"))
    cognito, gateway, cloudfront = (
        connection.client(s) for s in ("cognito-idp", "apigatewayv2", "cloudfront")
    )
    found = Found(
        parameters=_parameters(ssm),
        function=_exists(lambda n: lam.get_function(FunctionName=n), f"{prefix}-api", "Lambda"),
        table=_exists(lambda n: ddb.describe_table(TableName=n), f"{prefix}-main", "DynamoDB"),
        role=_exists(lambda n: iam.get_role(RoleName=n), f"{prefix}-api", "IAM"),
        pools=_named(
            cognito, "list_user_pools", ["UserPools"], "Cognito", "Id", "Name", f"{prefix}-owner"
        ),
        apis=_named(
            gateway, "get_apis", ["Items"], "API Gateway", "ApiId", "Name", f"{prefix}-api"
        ),
        distributions=_named(
            cloudfront,
            "list_distributions",
            ["DistributionList", "Items"],
            "CloudFront",
            "Id",
            "Comment",
            f"{prefix} dashboard",
        ),
    )
    if set(found.parameters) == APP_PARAMETERS and not found.owned():
        return Found()
    return found


def made_here(settings: Settings | None, account: str, region: str, prefix: str) -> bool:
    return (
        settings is not None
        and settings.created_by == MARKER
        and (settings.account, settings.region, settings.name_prefix) == (account, region, prefix)
    )


def recorded(state: str) -> set[tuple[str, str]]:
    """The (type, key) of every function, table, role, user pool, API and distribution the state
    holds: the name for the first three, the id for the others."""
    try:
        resources = json.loads(state)["resources"]
    except (ValueError, KeyError, TypeError):
        raise CloudError(
            "The platform state in the bucket is not something I can read. I changed nothing. "
            "Look at it with tofu by hand."
        ) from None
    held: set[tuple[str, str]] = set()
    for resource in resources:
        entry = KEYS.get(resource.get("type", ""))
        for instance in resource.get("instances", []) if entry else []:
            key = instance.get("attributes", {}).get(entry[0] if entry else "")
            if key:
                held.add((resource["type"], str(key)))
    return held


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
            f"Account {account} already has a relay deployment that this command didn't make, "
            f"or uses the names one would use: {found.describe()}. I changed nothing and I "
            "won't touch it. To set up another one, use another account, or a different "
            "--name-prefix if only the function, table, role, user pool, API or distribution "
            "names collide."
        )
    held = recorded(state) if state is not None else set()
    unrecorded = [label for kind, key, label in found.owned() if (kind, key) not in held]
    if unrecorded:
        many = len(unrecorded) > 1
        it = "them" if many else "it"
        raise CloudError(
            f"{', '.join(unrecorded)} {'are' if many else 'is'} in the account, and OpenTofu's "
            f"state does not record {it}. A run of this command that was stopped before OpenTofu "
            "recorded what it made leaves exactly that, but I know it only by its name and can't "
            f"tell {it} from another thing that uses the name. I changed nothing and I won't "
            f"adopt or delete {it}. If {it} {'are' if many else 'is'} left from a stopped run and "
            f"holds nothing you need, delete {it} yourself, in the AWS console or CLI, and run "
            "me again."
        )
