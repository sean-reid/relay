"""The outputs the owner's stack printed, read as if nothing in them could be trusted: each value
has the form this install's names give it, and each thing it names is in this account, is made
by the block `module` recorded, and runs the packages `module` uploaded."""

import base64
import json
import re
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import BotoCoreError, ClientError

from relay_cloud import existing
from relay_cloud.aws import Connection
from relay_cloud.errors import CloudError
from relay_cloud.module_block import FINISH_OUTPUTS
from relay_cloud.module_record import Record

LIST_OUTPUTS = ("worker_ssm_parameters", "api_scopes")
DIGEST = re.compile(r"-([0-9a-f]{12})\.zip$")
COMMAND = "terraform output -json relay | uv run relay-cloud finish --outputs -"


def how_to_get_them() -> str:
    return (
        "I read the outputs of your stack from a file or from standard input, and never run "
        "Terraform or OpenTofu myself. In the folder where you applied the block, run:\n"
        f"  {COMMAND}\n"
        "with `tofu` in place of `terraform` if that is what you use. If your stack calls the "
        "output something else, use that name."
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
    parts = urlsplit(value)
    hostname = parts.hostname or ""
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
        ("worker_zone", record.zone),
    ):
        if text[name] != wanted:
            raise _bad(f"The output {name} is {text[name]!r}, and this install has {wanted!r}.")
    _matches("worker_instance_id", text["worker_instance_id"], r"i-[0-9a-f]{8,17}")
    _matches("worker_data_volume_id", text["worker_data_volume_id"], r"vol-[0-9a-f]{8,17}")
    for line in (
        f"RELAY_API_URL={text['api_url']}",
        f"RELAY_AUTH_URL={text['auth_url']}",
        f"RELAY_AUTH_ISSUER={text['issuer_url']}",
        f"RELAY_CLI_CLIENT_ID={text['cli_client_id']}",
    ):
        if line not in text["cli_env"].splitlines():
            raise _bad(
                f"The output cli_env does not hold {line.split('=')[0]} as the other outputs say."
            )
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
    return {name: {"value": values[name]} for name in FINISH_OUTPUTS}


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
        zone = machine["Reservations"][0]["Instances"][0]["Placement"]["AvailabilityZone"]
        ec2.describe_volumes(VolumeIds=[value["worker_data_volume_id"]])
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
    if zone != record.zone:
        raise _bad(f"The worker is in {zone}, and the record says {record.zone}.")
