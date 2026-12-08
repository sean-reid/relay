"""`down` for an install the owner's own Terraform or OpenTofu stack looks after.

The stack owns the platform's resources, so `down` cannot destroy them. It turns off what could
start the worker again, lifts the deletion protections and empties the data buckets, and tells the
owner to take the module block out of the stack and apply. The ids it works on are the ones the
stack's outputs name, checked against the account as `finish` and `update` check them. They are
kept in the removal marker, so the run after the owner's apply needs no outputs: they are gone
with the block."""

import re
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import down_read, existing, finish_outputs, halt
from relay_cloud.aws import Connection
from relay_cloud.down_params import STACK_PATHS
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory, Resource
from relay_cloud.module_record import Record

MODULE = "module.relay"
DATA = ("inputs", "evidence", "reports")
FUNCTIONS = ("api", "lifecycle", "notify", "github-token")

NEXT_STEP = (
    "What is left is your stack's to remove. In your stack:\n"
    "  1. Delete the module block that calls relay, and the output that shows it.\n"
    "  2. Run `terraform apply` or `tofu apply`, and let it destroy the platform.\n"
    "  3. Run `uv run relay-cloud down` again, here. I check that it is gone, then remove the "
    "keys, the files and the state bucket.\n"
    "Apply with the block taken out. If you apply with the block still there, Terraform puts "
    "back what I turned off, and I turn it off again the next time you run me."
)


def _resource(kind: str, label: str, ident: str, index: str | None = None, **more: Any) -> Resource:
    return Resource(kind, label, MODULE, index, "", {"id": ident, **more})


def inventory_of(things: list[list[str]], prefix: str, account: str, cli_env: str) -> Inventory:
    """What the removal works on, made from the (type, id) pairs the marker keeps, with the names
    the groups look for."""
    found: list[Resource] = []
    for kind, ident in things:
        if kind == "aws_dynamodb_table":
            found.append(_resource(kind, "main", ident, name=ident))
        elif kind == "aws_lambda_function":
            found.append(
                _resource(kind, ident.removeprefix(f"{prefix}-"), ident, function_name=ident)
            )
        elif kind == "aws_s3_bucket":
            key = re.match(rf"{re.escape(prefix)}-(inputs|evidence|reports|dashboard)-", ident)
            which = key.group(1) if key else ""
            found.append(
                _resource(kind, "dashboard", ident)
                if which == "dashboard"
                else _resource(kind, "data", ident, which)
            )
        elif kind == "aws_cloudwatch_event_rule":
            found.append(_resource(kind, "lifecycle", ident, name=ident))
        elif kind == "aws_cognito_user_pool":
            found.append(_resource(kind, "main", ident))
        elif kind == "aws_instance":
            found.append(_resource(kind, "worker", ident))
        elif kind == "aws_ebs_volume":
            found.append(_resource(kind, "worker_data", ident))
        elif kind in ("aws_apigatewayv2_api", "aws_cloudfront_distribution"):
            found.append(_resource(kind, "main", ident))
    return Inventory(tuple(found), account, {"cli_env": {"value": cli_env}})


def _plain(ssm: Any, name: str) -> str | None:
    try:
        return str(ssm.get_parameter(Name=name)["Parameter"]["Value"])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ParameterNotFound":
            return None
        raise CloudError(f"I couldn't read {name}. I changed nothing.") from None
    except BotoCoreError:
        raise CloudError(f"I couldn't reach Parameter Store to read {name}.") from None


def _data_buckets(connection: Connection, value: dict[str, Any], prefix: str) -> list[str]:
    """The three data buckets share the dashboard bucket's suffix. The stack's own settings in
    Parameter Store must name the same ones, or the outputs are not this install's."""
    suffix = value["dashboard_bucket"].rsplit("-", 1)[1]
    names = {key: f"{prefix}-{key}-{suffix}" for key in DATA}
    ssm = connection.client("ssm")
    for key, name in (("inputs_bucket", names["inputs"]), ("evidence_bucket", names["evidence"])):
        held = _plain(ssm, f"/relay/config/{key}")
        if held is not None and held != name:
            raise CloudError(
                f"/relay/config/{key} says {held}, and the outputs lead to {name}. They are not "
                "from the install this account holds. I changed nothing."
            )
    return [names[key] for key in DATA]


def things_of(
    connection: Connection, text: str, record: Record, known: dict[str, str]
) -> tuple[list[list[str]], str]:
    """The (type, id) pairs to work on, and the settings text the stack printed, from outputs
    that are checked against the account first."""
    outputs = finish_outputs.check_forms(finish_outputs.parse(text), record)
    finish_outputs.check_account(connection, outputs, record, known)
    value = {name: item["value"] for name, item in outputs.items()}
    prefix = record.name_prefix
    api = (urlsplit(value["api_url"]).hostname or "").split(".")[0]
    things = [
        ["aws_dynamodb_table", value["table_name"]],
        *[
            ["aws_lambda_function", value[f"{name.replace('-', '_')}_function_name"]]
            for name in FUNCTIONS
        ],
        ["aws_cognito_user_pool", value["user_pool_id"]],
        ["aws_cloudfront_distribution", value["dashboard_distribution_id"]],
        ["aws_apigatewayv2_api", api],
        ["aws_s3_bucket", value["dashboard_bucket"]],
        *[["aws_s3_bucket", name] for name in _data_buckets(connection, value, prefix)],
        ["aws_instance", value["worker_instance_id"]],
        ["aws_ebs_volume", value["worker_data_volume_id"]],
        ["aws_cloudwatch_event_rule", f"{prefix}-lifecycle-schedule"],
    ]
    return things, str(value["cli_env"])


def nothing_in_aws(connection: Connection, prefix: str) -> bool:
    """`module` began and the stack never applied the block: no function, table, role, user pool,
    API or distribution of this install's names, and no stack parameter."""
    found = existing.look(connection, prefix)
    return not found.owned() and not any(n.startswith(STACK_PATHS) for n in found.parameters)


def put_back(connection: Connection, inventory: Inventory) -> list[str]:
    """What an apply with the block still in the stack turned on again."""
    back: list[str] = []
    events, lam = connection.client("events"), connection.client("lambda")
    ddb, cognito = connection.client("dynamodb"), connection.client("cognito-idp")
    try:
        for rule in inventory.of("aws_cloudwatch_event_rule"):
            if events.describe_rule(Name=rule.attributes["name"])["State"] == "ENABLED":
                back.append("the schedule that wakes the worker")
        name = halt.lifecycle_name(inventory)
        if name:
            held = lam.get_function_concurrency(FunctionName=name)
            if held.get("ReservedConcurrentExecutions") != 0:
                back.append("the function that starts the worker")
        for table in inventory.of("aws_dynamodb_table"):
            if ddb.describe_table(TableName=table.id)["Table"].get("DeletionProtectionEnabled"):
                back.append("the deletion protection on the table")
        for pool in inventory.of("aws_cognito_user_pool"):
            found = cognito.describe_user_pool(UserPoolId=pool.id)["UserPool"]
            if found.get("DeletionProtection") == "ACTIVE":
                back.append("the deletion protection on the user pool")
    except (ClientError, BotoCoreError):
        return back
    if down_read.awake(connection.client("ec2"), inventory):
        back.append("the worker, which is running")
    return back
