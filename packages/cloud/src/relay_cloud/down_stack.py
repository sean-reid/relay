"""`down` for an install the owner's own Terraform or OpenTofu stack looks after.

The stack owns the platform's resources, so `down` cannot destroy them. It turns off what could
start the worker again, lifts the deletion protections and empties the data buckets, and tells the
owner to take the module block out of the stack and apply. The ids it works on are the ones the
stack's outputs name, checked against the account as `finish` and `update` check them. They are
kept in the removal marker, so the run after the owner's apply needs no outputs: they are gone
with the block."""

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import down_read, existing, finish_outputs, halt
from relay_cloud.aws import Connection
from relay_cloud.down_params import STACK_PATHS
from relay_cloud.errors import CloudError
from relay_cloud.inventory import Inventory, Resource
from relay_cloud.module_record import Record
from relay_domain.commandline import from_checkout

MODULE = "module.relay"
DATA = ("inputs", "evidence", "reports")
FUNCTIONS = ("api", "lifecycle", "notify", "github-token")

NO_OUTPUTS = (
    "This install is looked after by your own stack, and part of it is in the account, so I "
    "read the stack's outputs to know what to empty and turn off. If your stack's apply "
    "stopped part way there are none: run the apply again until it succeeds, then run me. If "
    "it can't succeed, take the module block out of your stack and apply that. It stops at the "
    "deletion protection of the table and of the user pool, if they exist: switch those two "
    "off in the AWS console or with the CLI, then apply again.\n"
)
APPLIED_SINCE = (
    "The removal began when none of this install was in the account, and now something of it "
    "is. I need the stack's outputs to know what, and I changed nothing.\n"
)
NEVER_APPLIED = (
    "Your stack has none of the block in the account: no function, table, worker, data volume, "
    "network or bucket of this install, so I remove only the state bucket, the stored key and "
    "the files on this computer. If a block of yours is half applied, take it out of your "
    "stack and apply that first."
)
NEXT_STEP = (
    "What is left is your stack's to remove. In your stack:\n"
    "  1. Delete the module block that calls relay, and the output that shows it.\n"
    "  2. Run `terraform apply` or `tofu apply`, and let it destroy the platform.\n"
    f"  3. Run `{from_checkout('cloud down')}` again, here. I check that it is gone, then remove the "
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


def _settings_name_them(connection: Connection, names: dict[str, str]) -> None:
    """The stack's own settings in Parameter Store must name the inputs and the evidence bucket
    the outputs give. A missing one is as much a reason to stop as a different one."""
    ssm = connection.client("ssm")
    for key in ("inputs", "evidence"):
        held = _plain(ssm, f"/relay/config/{key}_bucket")
        if held != names[key]:
            said = "is not there" if held is None else f"says {held}"
            raise CloudError(
                f"/relay/config/{key}_bucket {said}, and the outputs name {names[key]}. I only "
                "empty buckets that the stack's own settings name too, so I changed nothing. "
                "Apply your stack again, then run me again."
            )


def things_of(
    connection: Connection, text: str, record: Record, known: dict[str, str]
) -> tuple[list[list[str]], str]:
    """The (type, id) pairs to work on, and the settings text the stack printed, from outputs
    that are checked against the account first."""
    outputs = finish_outputs.check_forms(finish_outputs.parse(text), record)
    finish_outputs.check_account(connection, outputs, record, known)
    value = {name: item["value"] for name, item in outputs.items()}
    prefix = record.name_prefix
    _settings_name_them(connection, value["bucket_names"])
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
        *[["aws_s3_bucket", name] for name in value["bucket_names"].values()],
        ["aws_instance", value["worker_instance_id"]],
        ["aws_ebs_volume", value["worker_data_volume_id"]],
        ["aws_cloudwatch_event_rule", f"{prefix}-lifecycle-schedule"],
    ]
    return things, str(value["cli_env"])


def _asked[T](action: str, call: Callable[[], T]) -> T:
    """One call of the look for the block's own things. One that is refused or fails names the
    permission, since no answer is not the answer that nothing is there."""
    try:
        return call()
    except ClientError as error:
        code = error.response.get("Error", {}).get("Code") or "an error"
        raise CloudError(
            f"I couldn't look for what the block made, because {action} answered {code}. I "
            f"changed nothing. Allow the profile to call {action} and run me again; I won't go "
            "on without looking."
        ) from None
    except BotoCoreError as error:
        raise CloudError(
            f"I couldn't reach AWS for {action} ({type(error).__name__}). I changed nothing. "
            "Run me again."
        ) from None


def _tagged(connection: Connection, prefix: str) -> list[str]:
    """What the block makes outside the names that existing.look knows, found by the Name tag it
    gives: the worker, its disk and its network."""
    ec2 = connection.client("ec2")
    named = {"Name": "tag:Name", "Values": [f"{prefix}-worker"]}
    machines = _asked(
        "ec2:DescribeInstances", lambda: ec2.describe_instances(Filters=[named])["Reservations"]
    )
    disks = _asked(
        "ec2:DescribeVolumes",
        lambda: ec2.describe_volumes(
            Filters=[{"Name": "tag:Name", "Values": [f"{prefix}-worker-data"]}]
        )["Volumes"],
    )
    networks = _asked("ec2:DescribeVpcs", lambda: ec2.describe_vpcs(Filters=[named])["Vpcs"])
    return [
        *(
            f"the worker machine {i['InstanceId']}"
            for r in machines
            for i in r["Instances"]
            if i["State"]["Name"] != "terminated"
        ),
        *(f"the data volume {v['VolumeId']}" for v in disks),
        *(f"the network {v['VpcId']}" for v in networks),
    ]


def _buckets_of(connection: Connection, prefix: str) -> list[str]:
    pattern = re.compile(rf"{re.escape(prefix)}-(dashboard|inputs|evidence|reports)-[0-9a-f]{{8}}")
    s3 = connection.client("s3")
    listed = _asked("s3:ListAllMyBuckets", lambda: s3.list_buckets()["Buckets"])
    return [f"the bucket {b['Name']}" for b in listed if pattern.fullmatch(b["Name"])]


def in_aws(connection: Connection, prefix: str) -> list[str]:
    """What of the block is in the account: a function, table, role, user pool, API or
    distribution by name, a stack parameter, the worker machine, its disk or network, or a
    dashboard or data bucket. Nothing here means `module` began and the stack never applied."""
    found = existing.look(connection, prefix)
    return [
        *(label for _, _, label in found.owned()),
        *(f"the parameter {n}" for n in found.parameters if n.startswith(STACK_PATHS)),
        *_tagged(connection, prefix),
        *_buckets_of(connection, prefix),
    ]


def nothing_in_aws(connection: Connection, prefix: str) -> bool:
    return not in_aws(connection, prefix)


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
