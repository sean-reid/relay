"""The outputs the owner's stack printed, read as if nothing in them could be trusted: each value
has the form this install's names give it, and each thing it names is in this account, is made
by the block `module` recorded, and runs the packages `module` uploaded."""

import base64
import json
import re
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import existing, finish_command
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.module_block import FINISH_OUTPUTS
from relay_cloud.module_record import Record

LIST_OUTPUTS = ("worker_ssm_parameters", "api_scopes")
DIGEST = re.compile(r"-([0-9a-f]{12})\.zip$")


def how_to_get_them(**given: Any) -> str:
    return (
        "I read the outputs of your stack from a file or from standard input, and never run "
        "Terraform or OpenTofu myself. From the relay checkout, run:\n"
        f"  {finish_command.command(**given)}\n"
        "with `tofu` in place of `terraform` if that is what you use, and the folder of your "
        "stack in place of PATH_TO_YOUR_STACK. If your stack calls the output something else, "
        "use that name."
    )


def _bad(why: str) -> CloudError:
    return CloudError(f"{why} I changed nothing.")


def parse(text: str) -> dict[str, Any]:
    """The JSON object `terraform output -json relay` prints."""
    if not text.strip():
        raise _bad(
            "There is nothing in the outputs, which is what a stack prints when the block is "
            "not applied yet, or has no output of that name. Apply the block, then run me again."
        )
    try:
        found = json.loads(text)
    except ValueError:
        raise _bad(
            "The outputs are not JSON. They are what `terraform output -json relay` prints."
        ) from None
    if not isinstance(found, dict):
        raise _bad(
            "The outputs are not an object. They are what `terraform output -json relay` prints."
        )
    if "value" in found and set(found) <= {"value", "type", "sensitive"}:
        raise _bad(
            "These look like the whole of `terraform output -json`. I need the one output the "
            "block adds: `terraform output -json relay`."
        )
    return found


def _string(values: dict[str, Any], name: str) -> str:
    value = values.get(name)
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"The output {name} is missing, empty or not text.")
    if name != "cli_env" and any(char.isspace() for char in value):
        raise _bad(f"The output {name} has white space in it.")
    return value


def _matches(name: str, value: str, pattern: str) -> None:
    if not re.fullmatch(pattern, value):
        raise _bad(f"The output {name} is {value!r}, which is not the form this install gives it.")


def _https(name: str, value: str, host: str) -> str:
    try:
        parts = urlsplit(value)
        port = parts.port
        hostname = parts.hostname or ""
    except ValueError:
        raise _bad(f"The output {name} is {value!r}, which is not an address.") from None
    if port is not None:
        raise _bad(
            f"The output {name} is {value!r}, which has a port, and this install's has none."
        )
    if (
        parts.scheme != "https"
        or not re.fullmatch(host, hostname)
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username
    ):
        raise _bad(f"The output {name} is {value!r}, which is not an address this install has.")
    return hostname


def check_forms(values: dict[str, Any], record: Record) -> dict[str, dict[str, Any]]:
    """Every output the block adds is there and has the form it has for this install. The
    result has the shape `tofu output -json` has: each name maps to {"value": ...}."""
    missing = [name for name in FINISH_OUTPUTS if name not in values]
    if missing:
        raise _bad(f"The outputs lack {', '.join(missing)}. Are they from this block?")
    prefix, region = re.escape(record.name_prefix), re.escape(record.region)
    text = {name: _string(values, name) for name in FINISH_OUTPUTS if name not in LIST_OUTPUTS}
    _https("api_url", text["api_url"], rf"[a-z0-9]+\.execute-api\.{region}\.amazonaws\.com")
    _https("auth_url", text["auth_url"], rf"[a-z0-9-]+\.auth\.{region}\.amazoncognito\.com")
    _https("dashboard_url", text["dashboard_url"], r"[A-Za-z0-9.-]+")
    _matches("user_pool_id", text["user_pool_id"], rf"{region}_[A-Za-z0-9]+")
    expected_issuer = f"https://cognito-idp.{record.region}.amazonaws.com/{text['user_pool_id']}"
    if text["issuer_url"] != expected_issuer:
        raise _bad(f"The output issuer_url is {text['issuer_url']!r}, not {expected_issuer}.")
    _matches("dashboard_bucket", text["dashboard_bucket"], rf"{prefix}-dashboard-[0-9a-f]{{8}}")
    _matches("dashboard_distribution_id", text["dashboard_distribution_id"], r"[A-Z0-9]{8,20}")
    for name in ("dashboard_client_id", "cli_client_id"):
        _matches(name, text[name], r"[a-z0-9]{10,40}")
    for name, wanted in (
        ("api_function_name", f"{record.name_prefix}-api"),
        ("lifecycle_function_name", f"{record.name_prefix}-lifecycle"),
        ("github_token_function_name", f"{record.name_prefix}-github-token"),
        ("table_name", f"{record.name_prefix}-main"),
    ):
        if text[name] != wanted:
            raise _bad(f"The output {name} is {text[name]!r}, and this install has {wanted!r}.")
    _matches("worker_instance_id", text["worker_instance_id"], r"i-[0-9a-f]{8,17}")
    _matches("worker_data_volume_id", text["worker_data_volume_id"], r"vol-[0-9a-f]{8,17}")
    _matches("worker_zone", text["worker_zone"], rf"{region}[a-z]")
    parameters = values["worker_ssm_parameters"]
    if not isinstance(parameters, list) or not all(
        isinstance(p, str) and p.startswith("/relay/secrets/") for p in parameters
    ):
        raise _bad("The output worker_ssm_parameters is not a list of parameter names.")
    scopes = values["api_scopes"]
    scopes = list(scopes.values()) if isinstance(scopes, dict) else scopes
    if (
        not isinstance(scopes, list)
        or not scopes
        or not all(isinstance(s, str) and s for s in scopes)
    ):
        raise _bad("The output api_scopes is not a list of scopes.")
    if text["cli_env"] != settings_text({**text, "api_scopes": scopes}):
        raise _bad(
            "The output cli_env is not what the other outputs make: it has a line they do not "
            "give, or lacks one."
        )
    return {name: {"value": values[name]} for name in FINISH_OUTPUTS}


def settings_text(values: dict[str, Any]) -> str:
    """The CLI's settings file, made from the checked values and not copied from cli_env."""
    scopes = " ".join(["openid", "email", *values["api_scopes"]])
    return "\n".join(
        [
            f"RELAY_API_URL={values['api_url']}",
            f"RELAY_AUTH_URL={values['auth_url']}",
            f"RELAY_AUTH_ISSUER={values['issuer_url']}",
            f"RELAY_CLI_CLIENT_ID={values['cli_client_id']}",
            f"RELAY_AUTH_SCOPES={scopes}",
            "",
        ]
    )


def _digest(key: str) -> str:
    found = DIGEST.search(key)
    return found.group(1) if found else ""


def _sha_of(lam: Any, function: str) -> str:
    code = lam.get_function_configuration(FunctionName=function)["CodeSha256"]
    return base64.b64decode(code).hex()[:12]


def check_account(
    connection: Connection, outputs: dict[str, dict[str, Any]], record: Record
) -> None:
    """The things the outputs name are this account's, this prefix's, made by this block, and
    running the packages that were recorded."""
    found = existing.look(connection, record.name_prefix)
    value = {name: outputs[name]["value"] for name in outputs}
    if not found.owned():
        raise _bad(
            f"Account {record.account} has none of relay's functions, tables or roles in "
            f"{record.region}, so the block is not applied here yet, or these outputs are from "
            "another account. Apply it with the profile you gave me, then run me again."
        )
    api_id = urlsplit(value["api_url"]).hostname.split(".")[0]
    for kind, ident, held in (
        ("user pool", value["user_pool_id"], found.pools),
        ("HTTP API", api_id, found.apis),
        ("dashboard distribution", value["dashboard_distribution_id"], found.distributions),
    ):
        if ident not in held:
            raise _bad(
                f"The {kind} {ident} in the outputs is not one of this account's relay "
                f"{record.name_prefix} resources. The outputs are from another install."
            )
    if found.function != value["api_function_name"] or found.table != value["table_name"]:
        raise _bad("The function or the table in the outputs is not in this account.")
    api, broker = _digest(record.api_artifact["s3_key"]), _digest(record.broker_artifact["s3_key"])
    lam, s3, ec2 = (connection.client(name) for name in ("lambda", "s3", "ec2"))
    cognito, cloudfront = connection.client("cognito-idp"), connection.client("cloudfront")
    try:
        for name, wanted in (
            ("api_function_name", api),
            ("lifecycle_function_name", api),
            ("github_token_function_name", broker),
        ):
            if _sha_of(lam, value[name]) != wanted:
                raise _bad(
                    f"{value[name]} does not run the package `module` uploaded for it. "
                    "It was changed since, or the block was applied with other packages."
                )
        s3.head_bucket(Bucket=value["dashboard_bucket"], ExpectedBucketOwner=record.account)
        machine = ec2.describe_instances(InstanceIds=[value["worker_instance_id"]])
        instance = machine["Reservations"][0]["Instances"][0]
        zone = instance["Placement"]["AvailabilityZone"]
        names = {t["Key"]: t["Value"] for t in instance.get("Tags", [])}
        volume = ec2.describe_volumes(VolumeIds=[value["worker_data_volume_id"]])["Volumes"][0]
        pool = cognito.describe_user_pool(UserPoolId=value["user_pool_id"])["UserPool"]
        clients = {
            c["ClientId"]
            for page in cognito.get_paginator("list_user_pool_clients").paginate(
                UserPoolId=value["user_pool_id"]
            )
            for c in page["UserPoolClients"]
        }
        found = cloudfront.get_distribution(Id=value["dashboard_distribution_id"])["Distribution"]
        aliases = found["DistributionConfig"].get("Aliases", {}).get("Items", [])
        domain = found["DomainName"]
    except (ClientError, BotoCoreError, IndexError, KeyError) as error:
        if isinstance(error, ClientError) and error.response.get("Error", {}).get("Code") in {
            "ResourceNotFoundException",
            "404",
            "NoSuchBucket",
            "InvalidInstanceID.NotFound",
            "InvalidVolume.NotFound",
        }:
            raise _bad(
                "Something the outputs name is not in this account: "
                f"{error.response['Error']['Code']}. They are from another install."
            ) from None
        raise CloudError(
            "I couldn't check the outputs against the account "
            f"({type(error).__name__}). I changed nothing. Run me again."
        ) from None
    if zone != value["worker_zone"] or volume["AvailabilityZone"] != zone:
        raise _bad(
            f"The worker is in {zone} and its disk in {volume['AvailabilityZone']}, and the "
            f"outputs say {value['worker_zone']}. They are from another install."
        )
    if names.get("Name") != f"{record.name_prefix}-worker":
        raise _bad(f"The machine {value['worker_instance_id']} is not this install's worker.")
    auth_host = urlsplit(value["auth_url"]).hostname or ""
    if auth_host != f"{pool.get('Domain')}.auth.{record.region}.amazoncognito.com":
        raise _bad("The output auth_url is not the sign-in address of this install's user pool.")
    for name in ("dashboard_client_id", "cli_client_id"):
        if value[name] not in clients:
            raise _bad(f"The output {name} is not an app client of this install's user pool.")
    shown = urlsplit(value["dashboard_url"]).hostname
    if shown != domain and shown not in aliases:
        raise _bad(
            "The output dashboard_url is not an address of this install's dashboard distribution."
        )
